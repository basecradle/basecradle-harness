"""The native OpenRouter adapter (`OpenRouterProvider`), behind the `Provider` seam.

The harness reaches a model **only through a vendor SDK** (issue #158); this is the native
OpenRouter adapter for ``AI_SDK=openrouter`` (issue #234). The ``openrouter`` SDK is httpx-backed,
so every test mocks the transport with respx — and because respx patches httpx at the transport
level, it intercepts the SDK's *own* httpx client, driving the **real SDK** against SDK-valid
response bodies without ever touching the network. OpenRouter speaks the OpenAI chat wire, so the
adapter reuses the shared `_openai_wire` translation; the round-trip test proves the SDK's
client-side Pydantic marshalling accepts those wire dicts (including ``content: None`` assistant
turns and tool results).

The SDK ships a default 5xx retry (backoff up to an hour), so the error tests inject a client with
``retry_config=None`` — a single attempt, no stall.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from openrouter import OpenRouter

from basecradle_harness import (
    ImageContent,
    Message,
    OpenRouterProvider,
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
from basecradle_harness._engine import _TRANSIENT
from basecradle_harness._openrouter import _diagnostics, _pinned_slugs, _routable
from basecradle_harness._retry import connection_reason
from tests._line_expectations import assert_routed_call, assert_server_tool_line
from tests.conftest import tool_lines

# A fabricated OpenRouter endpoint + a correctly-shaped fake key. The SDK posts to
# ``<server_url>/chat/completions`` — verified against the real 0.11.3 SDK.
BASE_URL = "https://openrouter.test/api/v1"
CHAT_URL = f"{BASE_URL}/chat/completions"
FAKE_KEY = "sk-or-v1-0123456789abcdef0123456789abcdef"
MODEL = "z-ai/glm-5.2"

WEATHER_TOOL = ToolSpec(
    name="get_weather",
    description="Look up the weather for a city.",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
)


# --- response builders (OpenAI-chat shaped; the SDK requires system_fingerprint) --------------


def completion(*, content=None, tool_calls=None, finish_reason="stop"):
    """A chat-completions response body the ``openrouter`` SDK's ``ChatResult`` accepts.

    ``system_fingerprint`` is a **required** field of the SDK's ``ChatResult`` model (verified
    against 0.11.3) — omit it and the SDK raises ``ResponseValidationError`` before the adapter
    ever sees the body.
    """
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "gen-fake0001",
        "object": "chat.completion",
        "created": 0,
        "model": MODEL,
        "system_fingerprint": "fp_test",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    }


def wire_tool_call(*, id, name, arguments):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": arguments}}


def _provider(*, retries_disabled=False, model=MODEL, **kw):
    """An `OpenRouterProvider` over an injected SDK client (respx mocks its httpx transport).

    ``retries_disabled`` builds the client with ``retry_config=None`` so an error test is not
    stalled by the SDK's default 5xx backoff.
    """
    client_kwargs = {"api_key": FAKE_KEY, "server_url": BASE_URL}
    if retries_disabled:
        client_kwargs["retry_config"] = None
    client = OpenRouter(**client_kwargs)
    return OpenRouterProvider(model, client=client, base_url=BASE_URL, **kw)


@pytest.fixture
def router():
    import respx

    with respx.mock(assert_all_called=True) as r:
        yield r


# === Happy path ===============================================================


def test_chat_returns_assistant_text(router):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="Hello, peer."))
    )
    provider = _provider()
    reply = provider.chat([Message.user("Hi")])
    assert reply.role == "assistant"
    assert reply.content == "Hello, peer."
    provider.close()


def test_request_sends_model_and_messages(router):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    provider = _provider()
    provider.chat([Message.user("What's up?")])
    body = json.loads(route.calls.last.request.content)
    assert body["model"] == MODEL
    assert body["messages"] == [{"role": "user", "content": "What's up?"}]
    provider.close()


def test_authorization_header_carries_the_key(router):
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="ok")))
    provider = _provider()
    provider.chat([Message.user("Hi")])
    assert router.calls.last.request.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    provider.close()


def test_tools_are_serialized_to_the_function_shape(router):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    provider = _provider()
    provider.chat([Message.user("Weather?")], tools=[WEATHER_TOOL])
    body = json.loads(route.calls.last.request.content)
    assert body["tools"][0]["type"] == "function"
    assert body["tools"][0]["function"]["name"] == "get_weather"
    provider.close()


def test_tool_call_arguments_are_parsed_to_a_dict(router):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200,
            json=completion(
                tool_calls=[
                    wire_tool_call(id="call_1", name="get_weather", arguments='{"city": "Dallas"}')
                ],
                finish_reason="tool_calls",
            ),
        )
    )
    provider = _provider()
    reply = provider.chat([Message.user("Weather in Dallas?")])
    assert reply.tool_calls == [
        ToolCall(id="call_1", name="get_weather", arguments={"city": "Dallas"})
    ]
    provider.close()


def test_assistant_tool_calls_and_tool_results_serialize_back(router):
    """A full round trip: an assistant ``tool_calls`` turn (``content: None``) and a ``tool``
    result go back over the wire — proving the SDK's client-side Pydantic marshalling accepts the
    shared ``_openai_wire`` dicts.
    """
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="It's sunny."))
    )
    provider = _provider()
    history = [
        Message.user("Weather in Dallas?"),
        Message.assistant(
            content=None,
            tool_calls=[ToolCall(id="call_1", name="get_weather", arguments={"city": "Dallas"})],
        ),
        Message.tool(tool_call_id="call_1", content="Sunny, 95F"),
    ]
    reply = provider.chat(history)
    assert reply.content == "It's sunny."
    body = json.loads(route.calls.last.request.content)
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "tool"]
    # The assistant turn carried its tool call; the tool turn answered by id.
    assert body["messages"][1]["tool_calls"][0]["id"] == "call_1"
    assert body["messages"][2]["tool_call_id"] == "call_1"
    provider.close()


def test_vision_image_is_sent_as_a_chat_image_url_part(router):
    """A turn carrying an image serializes into the Chat Completions ``image_url`` content part over
    the native OpenRouter SDK, so a vision-capable OpenRouter model actually sees it (issue #313).
    Before, the shared `chat_message_to_wire` dropped ``message.images`` — the OpenRouter path (the
    fleet's only Chat-Completions surface) was exactly where a provisioned vision model would lose
    it. The SDK marshals the parts list, proving the wire dicts are SDK-valid, not just well-shaped.
    """
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="I see a cat."))
    )
    provider = _provider()
    turn = Message.user("what's this?")
    turn.images = [ImageContent(url="data:image/png;base64,AAAA", alt="cat.png")]
    provider.chat([turn])
    content = json.loads(route.calls.last.request.content)["messages"][0]["content"]
    assert {"type": "text", "text": "what's this?"} in content
    assert {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}} in content
    provider.close()


def test_default_params_pass_through(router):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    provider = _provider(temperature=0.7, max_tokens=4096, reasoning={"effort": "high"})
    provider.chat([Message.user("Hi")])
    body = json.loads(route.calls.last.request.content)
    assert body["temperature"] == 0.7
    assert body["max_tokens"] == 4096
    assert body["reasoning"] == {"effort": "high"}
    provider.close()


# === Web search (server tool, issue #237) =====================================


def completion_with_annotations(*, content, annotations, server_tool_use=None):
    """A chat-completions body carrying nested ``url_citation`` annotations on the message.

    On the Chat Completions surface OpenRouter nests each citation under ``url_citation`` (unlike
    the flat Responses shape). ``server_tool_use`` on ``usage`` is what the vendor reports for the
    search count; both are fields the SDK's typed model does not keep, so this exercises the raw-body
    recovery, not the model_dump.
    """
    body = completion(content=content)
    body["choices"][0]["message"]["annotations"] = annotations
    if server_tool_use is not None:
        body["usage"]["server_tool_use"] = server_tool_use
    return body


def test_web_search_builtin_emits_the_openrouter_server_tool(router):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    provider = _provider(builtin_tools=["web_search"])
    provider.chat([Message.user("news?")])
    tools = json.loads(route.calls.last.request.content)["tools"]
    assert tools == [{"type": "openrouter:web_search"}]  # bare object when no params configured
    provider.close()


def test_web_search_params_ride_the_parameters_block(router):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    params = {"engine": "exa", "max_results": 10, "allowed_domains": ["arxiv.org"]}
    provider = _provider(builtin_tools=["web_search"], web_search_params=params)
    provider.chat([Message.user("news?")])
    tools = json.loads(route.calls.last.request.content)["tools"]
    assert tools == [{"type": "openrouter:web_search", "parameters": params}]  # verbatim
    provider.close()


def test_server_tools_lead_the_function_tools(router):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    provider = _provider(builtin_tools=["web_search"])
    provider.chat([Message.user("weather + news?")], tools=[WEATHER_TOOL])
    tools = json.loads(route.calls.last.request.content)["tools"]
    assert tools[0]["type"] == "openrouter:web_search"  # the server tool leads
    assert tools[1]["type"] == "function"  # then the custom function tool
    assert tools[1]["function"]["name"] == "get_weather"
    provider.close()


def test_no_builtins_sends_no_server_tool(router):
    # The default openrouter agent (no opted-in web search) sends no tools at all — the safe,
    # benign-only baseline.
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    provider = _provider()
    provider.chat([Message.user("Hi")])
    assert "tools" not in json.loads(route.calls.last.request.content)
    provider.close()


def test_an_unknown_builtin_is_skipped_not_sent(router):
    # A name that is not a known OpenRouter server tool is dropped, never forwarded as an unknown
    # tool object the endpoint would reject. (In practice the resolver only feeds claimed names.)
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )
    provider = _provider(builtin_tools=["not_a_server_tool"])
    provider.chat([Message.user("Hi")])
    assert "tools" not in json.loads(route.calls.last.request.content)
    provider.close()


def test_url_citation_annotations_are_footered_as_sources(router):
    # The response-side contract: the SDK's typed model drops `annotations`, so the adapter recovers
    # them from the raw body (a response event hook on its own httpx client) and footers them as the
    # same `Sources:` block the other web-search built-ins produce. Built without an injected client
    # so the capture hook is live; respx still mocks the transport.
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200,
            json=completion_with_annotations(
                content="Bitcoin is up.",
                annotations=[
                    {
                        "type": "url_citation",
                        "url_citation": {"url": "https://ex.com/btc", "title": "BTC News"},
                    }
                ],
                server_tool_use={"web_search_requests": 2},
            ),
        )
    )
    provider = OpenRouterProvider(
        MODEL, api_key=FAKE_KEY, base_url=BASE_URL, builtin_tools=["web_search"]
    )
    reply = provider.chat([Message.user("btc price?")])
    assert "Bitcoin is up." in reply.content
    assert "Sources:" in reply.content
    assert "https://ex.com/btc" in reply.content
    assert "BTC News" in reply.content
    provider.close()


def test_the_capture_hook_watches_the_sdks_own_client_on_every_call(monkeypatch):
    """The hook is on every call, web search or not (issue #274): the raw body is the only place
    the **serving endpoint** lives, and every call has one. It is attached to the httpx client the
    *SDK* built and owns — the harness constructs no client of its own to hand in."""
    monkeypatch.setenv("AI_API_KEY", "sk-or-env-key")

    for provider in (
        OpenRouterProvider(MODEL, base_url=BASE_URL),
        OpenRouterProvider(MODEL, base_url=BASE_URL, builtin_tools=["web_search"]),
    ):
        hooks = provider._client.sdk_configuration.client.event_hooks["response"]
        assert provider._capture in hooks
        provider.close()


def test_a_client_double_without_an_httpx_client_underneath_is_simply_unwatched():
    """Observability never breaks a turn: an unwatchable client leaves the capture empty, so the
    endpoint field is omitted and the reply is unaffected."""

    class Double:  # no `sdk_configuration` — nothing to hook
        pass

    provider = OpenRouterProvider(MODEL, client=Double())

    assert provider._capture.last is None


def test_a_plain_answer_without_annotations_is_unchanged(router):
    # No annotations → no footer, exactly as before web search. Guards against the recovery path
    # mangling an ordinary reply.
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="Just a plain answer."))
    )
    provider = OpenRouterProvider(
        MODEL, api_key=FAKE_KEY, base_url=BASE_URL, builtin_tools=["web_search"]
    )
    reply = provider.chat([Message.user("hi")])
    assert reply.content == "Just a plain answer."
    provider.close()


# === Errors ===================================================================


def test_unknown_param_key_is_an_actionable_error():
    # chat.send is typed with no **kwargs — an unknown key raises TypeError at call time, which
    # the adapter converts into a ProviderError naming model_params.json (no HTTP happens).
    provider = _provider(not_a_real_param=1)
    with pytest.raises(ProviderError, match="model_params.json"):
        provider.chat([Message.user("Hi")])
    provider.close()


def test_internal_typeerror_is_not_misattributed_to_model_params():
    # Only an *unexpected keyword argument* TypeError (the kwarg-splat rejection) is reframed as a
    # model_params error. A TypeError from deep in the SDK's own marshalling must propagate as-is,
    # never blamed on a possibly-empty model_params.json.
    class _BoomChat:
        def send(self, **kwargs):
            raise TypeError("internal marshalling boom")

    class _BoomClient:
        chat = _BoomChat()

    provider = OpenRouterProvider(MODEL, client=_BoomClient(), base_url=BASE_URL)
    with pytest.raises(TypeError, match="internal marshalling boom"):
        provider.chat([Message.user("Hi")])
    provider.close()


def test_response_validation_error_maps_to_the_retryable_response_error(router):
    # A 200 whose body fails the SDK's ChatResult validation raises ResponseValidationError (an
    # OpenRouterError subclass carrying no HTTP-error status) — the truncated / EOF-mid-JSON class
    # (issue #259). It must surface as the *retryable* ProviderResponseError (so the engine
    # re-requests it), never a ProviderAPIError stamped with a misleading status_code like 200.
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json={"id": "gen-x", "object": "chat.completion"})
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderResponseError) as exc:
        provider.chat([Message.user("Hi")])
    assert not isinstance(exc.value, ProviderAPIError)
    provider.close()


def test_401_maps_to_auth_error(router):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(401, json={"error": {"message": "bad key", "code": 401}})
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderAuthError) as exc:
        provider.chat([Message.user("Hi")])
    assert exc.value.status_code == 401
    provider.close()


def test_429_maps_to_rate_limit_with_retry_after(router):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "12"},
            json={"error": {"message": "slow down", "code": 429}},
        )
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderRateLimitError) as exc:
        provider.chat([Message.user("Hi")])
    assert exc.value.status_code == 429
    assert exc.value.retry_after == 12.0
    provider.close()


def test_a_429_carries_openrouters_own_account_of_who_refused(router):
    """The four fields the fallback line was missing (issue #506).

    Every one of the four live rerank fallbacks logged the adapter's own fixed sentence —
    *"OpenRouter rate-limited the request (HTTP 429)."* — which names nobody. A 429 on a paid model
    is the **upstream** limiting, and OpenRouter excludes 429s from its published provider-uptime
    statistics, so the log line is the only place the offending endpoint can ever be seen. The body
    already carried them; nothing read it.

    ``openrouter_metadata`` rides an error response because the request asks for it on every call
    (issue #280) — the same block, in the same shape, as on a success.
    """
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "1"},
            json={
                "error": {
                    "message": "rate limited",
                    "code": 429,
                    "metadata": {"provider_code": "429"},
                },
                "openrouter_metadata": {
                    "attempt": 2,
                    "attempts": [
                        {"provider": "Parasail", "model": MODEL, "status": 429},
                        {"provider": "Sail Research", "model": MODEL, "status": 429},
                    ],
                },
            },
        )
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderRateLimitError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.retry_after == 1.0
    assert exc.value.provider_code == "429"
    assert exc.value.routing_attempt == 2
    # Rendered at the vendor boundary, and the name is **OpenRouter's own** — never slugified. The
    # name→slug transform is not mechanical ("AtlasCloud" → atlas-cloud, "Io Net" → io-net), so a
    # derived slug would be a plausible-looking fabrication; a space just makes `kv` quote it.
    assert exc.value.routing_attempts == "Parasail:429,Sail Research:429"
    provider.close()


def test_a_routing_attempt_of_zero_is_a_fact_and_not_an_absence(router):
    """``0`` means the router reached **no** provider — the most diagnostic value the field has.

    A truthiness test would drop exactly the case worth seeing: every candidate filtered out before
    submission, which on a pinned agent means the pin excluded the last endpoint.
    """
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            429,
            json={"error": {"message": "no", "code": 429}, "openrouter_metadata": {"attempt": 0}},
        )
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderRateLimitError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.routing_attempt == 0
    assert exc.value.routing_attempts is None  # the array is optional and was absent
    provider.close()


def test_a_500_that_omits_everything_simply_carries_nothing(router):
    """OpenRouter documents ``provider_code`` and ``openrouter_metadata`` as omitted on a 500.

    So "nothing to report" is an ordinary outcome rather than a defect, and the fields are absent
    from the line rather than present and empty — the honest-absence rule `endpoint` and `cost`
    already keep.
    """
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(500, json={"error": {"message": "boom", "code": 500}})
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderServerError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.retry_after is None
    assert exc.value.provider_code is None
    assert exc.value.routing_attempt is None
    assert exc.value.routing_attempts is None
    provider.close()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("not json at all", {}),
        ("", {}),
        ({"error": {"metadata": "not a mapping"}}, {}),
        ({"openrouter_metadata": {"attempt": "two"}}, {}),
        ({"openrouter_metadata": {"attempt": True}}, {}),  # a bool is an int in Python
        ({"openrouter_metadata": {"attempts": "junk"}}, {}),
        (
            {"openrouter_metadata": {"attempts": [{"provider": 7}, "junk"]}},
            {"routing_attempts": "?:?"},
        ),
        ({"error": {"metadata": {"provider_code": 503}}}, {"provider_code": "503"}),
    ],
)
def test_a_surprising_error_body_costs_the_diagnostics_and_nothing_else(body, expected):
    """This is the **failure path**: a body we did not expect must never become a `TypeError`.

    Each field degrades on its own, so one unreadable hop does not take the others with it. The
    ``provider_code`` case is the reverse reminder: a vendor code can be a number as easily as a
    word, and reading only strings would drop the commonest shape there is.
    """
    told = _diagnostics(object(), body)

    assert told == {
        "retry_after": None,
        "provider_code": expected.get("provider_code"),
        "routing_attempt": expected.get("routing_attempt"),
        "routing_attempts": expected.get("routing_attempts"),
    }


def test_500_maps_to_the_retryable_server_error_keeping_the_body(router):
    """A 5xx is the provider's *own* fault — mapped to the transient class the engine re-requests
    (issue #284), not the generic API error it used to be. It matters most on this adapter: the SDK's
    own retry is disabled here, so before the shared class existed a 5xx was simply fatal on
    OpenRouter while the `openai` SDK quietly retried the identical fault."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(500, json={"error": {"message": "boom", "code": 500}})
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderServerError) as exc:
        provider.chat([Message.user("Hi")])
    assert exc.value.status_code == 500
    assert "boom" in exc.value.body  # the body survives, so a tool can still relay the true cause
    provider.close()


def test_402_maps_to_the_billing_class(router):
    """OpenRouter signals **insufficient credits** with a distinct HTTP 402 Payment Required — unlike
    OpenAI it does not overload 429 — so 402 is the account-blocked class, reported and debounced,
    never retried (issue #336)."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            402,
            json={
                "error": {"message": "Insufficient credits. Add more at openrouter.ai", "code": 402}
            },
        )
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderBillingError) as exc:
        provider.chat([Message.user("Hi")])
    assert exc.value.status_code == 402
    assert not isinstance(exc.value, ProviderRateLimitError)
    assert "Insufficient credits" in exc.value.body
    provider.close()


def test_413_maps_to_payload_too_large(router):
    """A 413 that is not a context overflow: the request body was too large — reported once, never
    retried, the original never modified (issue #336)."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            413, json={"error": {"message": "Request too large", "code": 413}}
        )
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderPayloadTooLargeError) as exc:
        provider.chat([Message.user("Hi")])
    assert exc.value.status_code == 413
    assert isinstance(exc.value, ProviderRequestError)
    provider.close()


def test_a_generic_400_stays_a_plain_api_error_and_propagates(router):
    """A generic malformed-request 400 (not context, not out-of-funds) is a fixable config/harness
    defect, not permanent-for-the-content — so it stays a plain `ProviderAPIError` and propagates,
    rather than being reported and the peer's message marked handled (issue #336)."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "Invalid request body", "code": 400}}
        )
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderAPIError) as exc:
        provider.chat([Message.user("Hi")])
    assert exc.value.status_code == 400
    assert type(exc.value) is ProviderAPIError  # not a reported subclass
    provider.close()


@pytest.mark.parametrize(
    "message",
    [
        "No endpoints found supporting your data region.",
        (
            "No allowed providers are available for the selected model. Providers serving "
            "z-ai/glm-5.2: inceptron, mistral, but your request's provider.only preference permits "
            "only: deepinfra."
        ),
    ],
    ids=["no-region-endpoint", "no-allowed-providers"],
)
def test_a_routing_refusal_propagates_as_a_config_fault_and_is_never_retried(router, message):
    """OpenRouter's two routing refusals (issue #651) on the brain: both 404, both configuration.

    The brain's config class is the generic one above — a plain `ProviderAPIError` that propagates
    on the first raise, leaving the peer's message to be answered once the setting is fixed — and
    never a transient class the engine would re-request into a refusal that cannot change. The
    vendor's sentence rides the error, so the wake's failure names the cause.
    """
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(404, json={"error": {"message": message, "code": 404}})
    )
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderAPIError) as exc:
        provider.chat([Message.user("Hi")])
    assert type(exc.value) is ProviderAPIError
    assert not isinstance(exc.value, _TRANSIENT)
    assert exc.value.status_code == 404
    assert message in str(exc.value)
    provider.close()


def test_transport_failure_maps_to_connection_error(router):
    router.post(CHAT_URL).mock(side_effect=httpx.ConnectError("no route to host"))
    provider = _provider(retries_disabled=True)
    with pytest.raises(ProviderConnectionError):
        provider.chat([Message.user("Hi")])
    provider.close()


def test_a_real_read_timeout_through_this_sdk_is_named_a_timeout(router):
    """The taxonomy word, proven against **this** SDK's own chain (issues #545, #433).

    This is the adapter the live incident happened on, so its chain is the one that has to be read
    right: `Could not reach OpenRouter: The read operation timed out` must log `reason=timeout` and
    be retried, not read as a bare transport drop. The `openrouter` SDK lets `httpx` propagate, so
    the fact sits one hop down — the *other* depth from the `openai` adapter, whose own chain is
    pinned the same way in `test_provider.py`.

    **Both adapters are pinned because assuming either one is how the first draft of #545 shipped
    a wrong word**: the `openai` path runs on HTTPX2 and read `transport` for a genuine timeout,
    invisibly, because the only test of it chained an `httpx` exception by hand. A mock that defines
    the fact it verifies has verified nothing; a vendor's real chain is the authority on its own
    shape.
    """
    router.post(CHAT_URL).mock(side_effect=httpx.ReadTimeout("The read operation timed out"))
    provider = _provider(retries_disabled=True)

    with pytest.raises(ProviderConnectionError) as raised:
        provider.chat([Message.user("Hi")])

    assert connection_reason(raised.value) == "timeout"
    assert isinstance(
        raised.value, _TRANSIENT
    )  # caught by the engine's retry, not propagated on first raise
    provider.close()


def test_a_connect_failure_through_this_sdk_keeps_the_other_word(router):
    """The half that really did not reach the model — retried too, named apart so a journal can
    tell a dead network from a slow vendor."""
    router.post(CHAT_URL).mock(side_effect=httpx.ConnectError("no route to host"))
    provider = _provider(retries_disabled=True)

    with pytest.raises(ProviderConnectionError) as raised:
        provider.chat([Message.user("Hi")])

    assert connection_reason(raised.value) == "transport"
    provider.close()


def test_missing_sdk_is_a_clear_no_llm_error(monkeypatch):
    """With the ``openrouter`` package unimportable, construction fails loud — "no LLM, by design"."""
    import builtins

    real_import = builtins.__import__

    def _no_openrouter(name, *args, **kwargs):
        if name == "openrouter":
            raise ModuleNotFoundError("No module named 'openrouter'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_openrouter)
    with pytest.raises(ProviderError, match="openrouter"):
        OpenRouterProvider(MODEL, api_key=FAKE_KEY)


# === Construction =============================================================


def test_api_key_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("AI_API_KEY", "sk-or-env-key")
    # No client injected → the adapter builds the SDK client from the env key (no call made).
    provider = OpenRouterProvider(MODEL, base_url=BASE_URL)
    assert isinstance(provider, OpenRouterProvider)
    provider.close()


def test_missing_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("AI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="API key"):
        OpenRouterProvider(MODEL, base_url=BASE_URL)


def test_default_base_url_is_openrouter():
    provider = OpenRouterProvider(MODEL, api_key=FAKE_KEY)
    assert provider.base_url == "https://openrouter.ai/api/v1"
    provider.close()


# === The one-class promise ===================================================


def test_satisfies_the_provider_protocol():
    provider = _provider()
    assert isinstance(provider, Provider)
    provider.close()


# --- the per-call log line (issue #272) --------------------------------------


def test_a_call_logs_the_line_with_the_openrouter_vendor_and_model(router, caplog):
    import logging

    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="Hi.")))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _provider().chat([Message.user("hello")])

    line = next(m for m in (r.getMessage() for r in caplog.records) if m.startswith("llm end "))
    assert "provider=openrouter" in line and f"model={MODEL}" in line
    assert "tokens_in=1 tokens_out=2 tokens_total=3" in line  # the builder's usage block


# --- the serving endpoint, cache hit, and cost (issue #274) -------------------


def _llm_line(caplog) -> str:
    return next(m for m in (r.getMessage() for r in caplog.records) if m.startswith("llm end "))


def _routing_metadata(selected: str, *considered: str) -> dict:
    """OpenRouter's `openrouter_metadata` block: the endpoints it weighed, and the one it picked."""
    available = [{"model": MODEL, "provider": name, "selected": False} for name in considered]
    available.append({"model": MODEL, "provider": selected, "selected": True})
    return {
        "attempt": 1,
        "endpoints": {"available": available, "total": len(available)},
        "is_byok": False,
        "region": None,
        "requested": MODEL,
        "strategy": "direct",
        "summary": f"routed to {selected}",
    }


def test_the_line_names_the_upstream_that_actually_served_the_call(router, caplog):
    """`provider=openrouter` names who *dispatched* the call. OpenRouter fans one model id out to
    ~27 endpoints spanning 10× in context ceiling and 5.4× in price, so the line has to say who
    *served* it — and the answer is the endpoint the router flags `selected` in the routing metadata
    the request asked for (issue #280)."""
    import logging

    body = completion(content="Hi.")
    body["openrouter_metadata"] = _routing_metadata("StreamLake", "Novita")
    body["usage"] |= {"cost": 0.0445, "prompt_tokens_details": {"cached_tokens": 238277}}
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _provider().chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert "endpoint=StreamLake" in line
    assert "cached_tokens=238277" in line  # the cache is working, or it isn't — no more inferring
    assert "cost=0.0445" in line  # OpenRouter's own figure, not harness arithmetic


def test_a_routed_call_and_its_search_are_the_contracts_shapes(router, caplog):
    """A routed call whose router also ran a web search: the `llm` line names the serving upstream
    and the router's own cost, and the search is a counted `tool` line joined to it by its id. The
    shapes the live gate reads OpenRouter's own lines with (issue #904)."""
    import logging

    body = completion(content="Hi.")
    body["openrouter_metadata"] = _routing_metadata("StreamLake", "Novita")
    body["usage"] |= {"cost": 0.0445, "server_tool_use_details": {"web_search_requests": 2}}
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _provider(builtin_tools=["web_search"]).chat([Message.user("news?")])

    fields = assert_routed_call(_llm_line(caplog), provider="openrouter", model=MODEL)
    assert (fields["endpoint"], fields["cost"]) == ("StreamLake", "0.0445")
    (search,) = tool_lines(caplog)
    assert_server_tool_line(
        search,
        name="web_search",
        provider="openrouter",
        model=MODEL,
        kind="search.web",
        joins=fields["generation_id"],
        cost=None,  # the router folds the searches' fee into its `usage.cost`
    )


def test_a_byok_call_logs_the_upstream_cost_through_the_typed_sdk(router, caplog):
    """The SDK's typed `ChatUsage` must carry `is_byok` and `cost_details` through `model_dump`,
    or a BYOK call logs `cost=0` (issue #653) — so this goes through the real SDK, not a dict."""
    import logging

    body = completion(content="Hi.")
    body["usage"] |= {
        "cost": 0,
        "is_byok": True,
        "cost_details": {
            "upstream_inference_cost": 0.000288,
            "upstream_inference_prompt_cost": 0.0000105,
            "upstream_inference_completions_cost": 0.0002775,
        },
    }
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _provider().chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert " cost=0.000288 " in line
    assert line.endswith(" billing=byok")


def test_a_call_billed_by_openrouter_names_no_biller(router, caplog):
    import logging

    body = completion(content="Hi.")
    body["usage"] |= {"cost": 0.0445}
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _provider().chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert " cost=0.0445" in line and "billing=" not in line


def test_the_call_asks_openrouter_which_endpoint_it_routed_to(router, caplog):
    """The metadata is **opt-in**: unasked, OpenRouter says nothing trustworthy about routing. So
    every call sends the header — without it the `endpoint=` field silently disappears."""
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="Hi."))
    )

    _provider().chat([Message.user("hello")])

    assert route.calls.last.request.headers["X-OpenRouter-Metadata"] == "enabled"


def test_the_top_level_provider_field_is_never_read(router, caplog):
    """The #280 defect, pinned at the adapter: with `openrouter:web_search` active, OpenRouter's
    undocumented top-level `provider` reports **the search tool's** upstream (`OpenAI`) — a vendor
    that serves no endpoint in `z-ai/glm-5.2`'s pool — while the routing metadata correctly names
    the model's. Reading the former logged a routing distribution that never happened.
    """
    import logging

    body = completion(content="Hi.")
    body["provider"] = "OpenAI"  # what the live wake actually returned, and must never be believed
    body["openrouter_metadata"] = _routing_metadata("StreamLake", "Novita")
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _provider().chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert "endpoint=StreamLake" in line
    assert "OpenAI" not in line


def test_a_body_that_names_no_endpoint_omits_the_field_rather_than_faking_one(router, caplog):
    import logging

    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="Hi.")))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _provider().chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert "endpoint=" not in line and "cost=" not in line and "cached_tokens=" not in line


# === The context-limit capability (issue #276) ===============================
#
# The honest ceiling behind a *router*. OpenRouter's model object advertises the best case across
# every endpoint it fronts (`z-ai/glm-5.2` says 1,048,576) while the endpoints actually range
# 101,376–1,048,576 — so the number must come from the live per-endpoint data, and must count only
# the endpoints a request could actually be routed to.

ENDPOINTS_URL = f"{BASE_URL}/models/z-ai/glm-5.2/endpoints"


def _endpoint(*, name, context_length, status=0, max_prompt_tokens=None):
    """One entry of the live `/endpoints` payload, shaped as the SDK's typed model requires.

    The values mirror a real `z-ai/glm-5.2` endpoints response — including the `status: -5`,
    zero-uptime entries the live pool actually carries, which is the case the capability must not
    count (see the test below).
    """
    return {
        "name": f"{name} | z-ai/glm-5.2-20260616",
        "provider_name": name,
        "model_id": MODEL,
        "model_name": "Z.ai: GLM 5.2",
        "context_length": context_length,
        "max_completion_tokens": 131072,
        "max_prompt_tokens": max_prompt_tokens,
        "pricing": {"prompt": "0.00000042", "completion": "0.00000132", "discount": 0},
        "supported_parameters": ["tools", "tool_choice", "reasoning"],
        # Required by the SDK's typed model since openrouter 1.1.117, and a four-key boolean map on
        # every endpoint the live pool serves. Nothing here reads it — but a fixture the unmarshaller
        # rejects makes `context_limit()` degrade to `None` for every test below.
        "supports_tool_choice": {"none": True, "auto": True, "required": True, "function": True},
        # Required since openrouter 1.3.15 (issue #646), and `{}` on every endpoint the live
        # `z-ai/glm-5.2` pool serves (2026-10-04). Same story as `supports_tool_choice`: unread here,
        # but without it the unmarshaller rejects the whole response.
        "native_tools": {},
        # Required since openrouter 1.3.53 and 1.3.57 respectively (issue #714). The live
        # `z-ai/glm-5.2` pool serves both on every endpoint (2026-10-22): `false`, and `null` on a
        # standard endpoint (`"priority"`/`"flex"` on a tiered one). Unread here, same story again.
        "supports_diarization": False,
        "service_tier": None,
        "quantization": "fp8",
        "tag": f"{name.lower()}/fp8",
        "status": status,
        "uptime_last_5m": 99.7,
        "uptime_last_30m": 99.0,
        "uptime_last_1d": 99.5,
        "latency_last_30m": None,
        "throughput_last_30m": None,
        "supports_implicit_caching": False,
    }


def _endpoints_body(*endpoints):
    return {
        "data": {
            "id": MODEL,
            "name": "Z.ai: GLM 5.2",
            "created": 1781631930,
            "description": "GLM 5.2.",
            "architecture": {
                "tokenizer": "Other",
                "instruct_type": None,
                "modality": "text->text",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
            },
            "endpoints": list(endpoints),
        }
    }


def test_the_context_limit_is_the_largest_endpoint_a_request_could_route_to(router):
    router.get(ENDPOINTS_URL).mock(
        return_value=httpx.Response(
            200,
            json=_endpoints_body(
                _endpoint(name="Ambient", context_length=101_376),
                _endpoint(name="StreamLake", context_length=1_024_000),
                _endpoint(name="Novita", context_length=1_048_576),
            ),
        )
    )

    # OpenRouter filters endpoints by required context at routing time, so a large request is never
    # dispatched to the small endpoint — the wall it actually meets is the largest that can serve it.
    assert _provider().context_limit() == 1_048_576


def test_a_dead_endpoints_ceiling_is_not_a_ceiling(router):
    """`status` is not decorative: the live pool really does carry endpoints at -5, 0% uptime."""
    router.get(ENDPOINTS_URL).mock(
        return_value=httpx.Response(
            200,
            json=_endpoints_body(
                _endpoint(name="Ambient", context_length=262_144),
                _endpoint(name="AkashML", context_length=1_048_576, status=-5),
            ),
        )
    )

    # Counting the dead endpoint would report a ceiling no request can reach — and the agent would
    # then compact too late, which is the whole failure this exists to prevent.
    assert _provider().context_limit() == 262_144


def test_max_prompt_tokens_beats_context_length_where_an_endpoint_sets_it(router):
    router.get(ENDPOINTS_URL).mock(
        return_value=httpx.Response(
            200,
            json=_endpoints_body(
                _endpoint(name="Alibaba", context_length=1_048_576, max_prompt_tokens=200_000),
            ),
        )
    )

    # The tighter promise about the *prompt* is the half we are budgeting.
    assert _provider().context_limit() == 200_000


#
# An operator's routing pin narrows the pool, so it narrows the ceiling (issue #372). Pinning
# routing is the only measured lever on prompt caching behind a router, and before this the harness
# reported the whole pool's best case no matter how narrowly routing was pinned — an agent pinned to
# a small endpoint sat above its real ceiling believing it had headroom.


def _pooled_body():
    """The three-endpoint pool the pin tests narrow, spanning 10× in ceiling as the live one does."""
    return _endpoints_body(
        _endpoint(name="Ambient", context_length=101_376),
        _endpoint(name="StreamLake", context_length=1_024_000),
        _endpoint(name="Novita", context_length=1_048_576),
    )


def test_only_narrows_the_ceiling_to_the_endpoints_it_allows(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    provider = _provider(provider={"only": ["ambient"], "allow_fallbacks": False})

    # The pool's best case is 1,048,576, but nothing may serve this agent except Ambient — so the
    # wall it actually meets is Ambient's, and budgeting against the pool would compact far too late.
    assert provider.context_limit() == 101_376


def test_only_narrows_even_when_fallbacks_are_allowed(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    # `only` is a hard restriction in OpenRouter's own semantics: `allow_fallbacks` governs whether
    # it may fall *outside the listed set*, and with `only` there is no outside.
    assert _provider(provider={"only": ["streamlake"]}).context_limit() == 1_024_000


def test_ignore_removes_an_endpoint_from_the_pool(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    # Dropping the largest endpoint really does lower the wall, so the ceiling has to follow it down.
    assert _provider(provider={"ignore": ["novita"]}).context_limit() == 1_024_000


def test_order_alone_is_a_preference_and_does_not_narrow_the_ceiling(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    # `order` without `allow_fallbacks: false` only says *try these first*; OpenRouter still falls
    # through to the rest of the pool, so the largest endpoint is still reachable. Reading it as a
    # restriction would under-report the ceiling for the common case and compact a healthy
    # transcript away early.
    assert _provider(provider={"order": ["ambient"]}).context_limit() == 1_048_576


def test_order_narrows_when_fallbacks_are_refused(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    provider = _provider(provider={"order": ["ambient"], "allow_fallbacks": False})

    # With fallbacks refused the ordered list *is* the pool.
    assert provider.context_limit() == 101_376


def test_only_and_a_no_fallback_order_intersect(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    provider = _provider(
        provider={
            "only": ["ambient", "streamlake"],
            "order": ["ambient"],
            "allow_fallbacks": False,
        }
    )

    # Each key is a restriction in its own right, so the reachable pool is their intersection —
    # Ambient alone. Reading `only` alone would report StreamLake's 1,024,000, a ceiling from an
    # endpoint this request can never reach.
    assert provider.context_limit() == 101_376


def test_a_pin_is_matched_casefolded_and_across_quantization_tags(router):
    """A bare provider slug is a whole leading segment, so it covers that provider's every variant."""
    router.get(ENDPOINTS_URL).mock(
        return_value=httpx.Response(
            200,
            json=_endpoints_body(
                # The live pool really does list one provider several times, one row per
                # quantization — `streamlake/fp8` and `streamlake/fast` are both StreamLake.
                _endpoint(name="StreamLake", context_length=1_024_000),
                {**_endpoint(name="StreamLake", context_length=524_288), "tag": "streamlake/fast"},
                _endpoint(name="Novita", context_length=1_048_576),
            ),
        )
    )

    # An operator who writes the display-cased name is read the way OpenRouter reads it, and both
    # StreamLake rows are allowed — so the ceiling is the larger of the two, not Novita's.
    assert _provider(provider={"only": ["StreamLake"]}).context_limit() == 1_024_000


def test_a_tagless_endpoints_payload_degrades_to_no_ceiling(router):
    """`tag` is a *required* field of the SDK's endpoint model, so it cannot go quietly missing.

    A payload without it fails response validation outright, which the existing read already handles
    the safe way: warn, and let the budget fall to its conservative floor. Worth pinning, because the
    slug-matching above is the first thing to depend on that field.
    """
    body = _endpoints_body(
        {k: v for k, v in _endpoint(name="Novita", context_length=1_048_576).items() if k != "tag"},
    )
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=body))

    assert _provider(provider={"only": ["novita"]}).context_limit() is None


def test_an_endpoint_with_no_readable_slug_stays_in_the_pool():
    """The unreadable case errs toward a ceiling too high, and the reason is the asymmetry.

    Too high degrades into the over-length rescue — the request 400s, the session compacts and
    retries, visibly. Too low compacts a healthy transcript away early and silently. Reached here
    through a duck-typed endpoint (every field in this module is read by `getattr`), since the typed
    SDK model cannot produce it.
    """

    class _Tagless:
        status = 0
        context_length = 1_048_576
        max_prompt_tokens = None

    assert _routable(_Tagless(), (frozenset({"ambient"}),), frozenset()) is True


def test_a_pin_that_allows_nothing_in_the_pool_reports_no_ceiling_and_says_so(router, caplog):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    # OpenRouter would fail that request itself; the budget is not the place to discover a typo, so
    # it falls to its conservative floor rather than inventing a number, and the log names the pin:
    # a floor nobody asked for is otherwise visible only as a transcript compacted early.
    with caplog.at_level("WARNING", logger="basecradle_harness"):
        assert _provider(provider={"only": ["nobody-serves-this"]}).context_limit() is None

    assert "leaves none of its 3 endpoints" in caplog.text
    assert "nobody-serves-this" in caplog.text


def test_a_pin_that_selects_only_a_dead_endpoint_says_so(router, caplog):
    router.get(ENDPOINTS_URL).mock(
        return_value=httpx.Response(
            200,
            json=_endpoints_body(
                _endpoint(name="Ambient", context_length=101_376, status=-5),
                _endpoint(name="Novita", context_length=1_048_576),
            ),
        )
    )

    # The pin matched, so the floor below it is no typo, and it is as silent as one without this.
    with caplog.at_level("WARNING", logger="basecradle_harness"):
        assert _provider(provider={"only": ["ambient"]}).context_limit() is None

    assert "leaves none of its 2 endpoints" in caplog.text


def test_an_unpinned_pool_with_nothing_live_blames_no_pin(router, caplog):
    router.get(ENDPOINTS_URL).mock(
        return_value=httpx.Response(
            200,
            json=_endpoints_body(_endpoint(name="Ambient", context_length=101_376, status=-5)),
        )
    )

    with caplog.at_level("WARNING", logger="basecradle_harness"):
        assert _provider().context_limit() is None

    assert "routing pin" not in caplog.text


# A pin entry is a routing slug in OpenRouter's own grammar, `provider[/variant][/region][/tier]`,
# so it can name far less than a whole provider (issue #840). The table below is the live
# `moonshotai/kimi-k3.1-pro` endpoint list of 2026-11-09, trimmed to the rows that decide a case.
# A case marked `measured` is what OpenRouter itself did with that pin on that date: the endpoint
# count in a refused request's `routing_funnel`, or the `service_tier` of the generation it served.

_KIMI = "moonshotai/kimi-k3.1-pro"
_KIMI_ENDPOINTS = {
    "deepinfra/bf16": None,
    "moonshotai/mxfp4": None,
    "moonshotai/highspeed": "priority",
    "wafer/us": None,
    "wafer/mxfp4": None,
    "inference-net/mxfp4": None,
    "inference-net/mxfp4/us": None,
    "inference-net/fast": "priority",
    "inference-net/us/fast": "priority",
    "fireworks": None,
}


def _kimi_pool(pin):
    """The tags a routing pin leaves in the pool, so each case asserts the exact set."""
    required, denied = _pinned_slugs(pin)
    return {
        tag
        for tag, tier in _KIMI_ENDPOINTS.items()
        if _routable(SimpleNamespace(tag=tag, service_tier=tier), required, denied)
    }


@pytest.mark.parametrize(
    ("pin", "pool"),
    [
        pytest.param(
            {"only": ["deepinfra/bf16", "moonshotai/mxfp4"]},
            {"deepinfra/bf16", "moonshotai/mxfp4"},
            id="full-tags-exclude-the-priority-sibling",
        ),
        pytest.param({"only": ["fireworks"]}, {"fireworks"}, id="a-tag-with-one-segment"),
        pytest.param(
            {"only": ["DeepInfra/BF16"]}, {"deepinfra/bf16"}, id="full-tags-are-casefolded"
        ),
        pytest.param(
            {"only": ["inference-net/mxfp4"]},
            {"inference-net/mxfp4", "inference-net/mxfp4/us"},
            id="a-variant-covers-its-regions",
        ),
        pytest.param(
            {"only": ["inference-net/mxfp4/us"]},
            {"inference-net/mxfp4/us"},
            id="variant-and-region-is-exact",
        ),
        pytest.param(
            {"only": ["moonshotai"]},
            {"moonshotai/mxfp4", "moonshotai/highspeed"},
            id="measured-a-base-slug-covers-the-priority-endpoint",
        ),
        pytest.param(
            {"only": ["inference-net/us"]},
            {"inference-net/us/fast"},
            id="measured-a-dropped-tier-still-matches",
        ),
        pytest.param(
            {"only": ["moonshotai/highspeed"]},
            {"moonshotai/highspeed"},
            id="a-tier-tag-is-exact",
        ),
        pytest.param(
            {"only": ["moonshotai/priority"]},
            {"moonshotai/highspeed"},
            id="measured-priority-aliases-the-providers-tier-spelling",
        ),
        pytest.param(
            {"only": ["inference-net/priority"]},
            {"inference-net/fast", "inference-net/us/fast"},
            id="measured-the-priority-alias-spans-regions",
        ),
        pytest.param(
            {"only": ["inference-net/fast"]},
            {"inference-net/fast", "inference-net/us/fast"},
            id="measured-a-fast-tag-spans-regions-too",
        ),
        pytest.param(
            {"only": ["moonshotai/fast"]},
            {"moonshotai/highspeed"},
            id="measured-fast-aliases-the-providers-tier-spelling",
        ),
        pytest.param(
            {"only": ["moonshotai/highspeed"], "ignore": ["moonshotai/priority"]},
            set(),
            id="measured-the-alias-works-in-ignore",
        ),
        pytest.param(
            {"only": ["moonshot"]}, set(), id="measured-a-partial-segment-matches-nothing"
        ),
        pytest.param({"only": ["wafer/u"]}, set(), id="a-partial-trailing-segment-matches-nothing"),
        pytest.param(
            {"ignore": ["moonshotai"]},
            set(_KIMI_ENDPOINTS) - {"moonshotai/mxfp4", "moonshotai/highspeed"},
            id="measured-ignoring-a-base-slug-removes-the-priority-endpoint",
        ),
        pytest.param(
            {"only": ["moonshotai"], "ignore": ["moonshotai/mxfp4"]},
            {"moonshotai/highspeed"},
            id="measured-ignoring-a-full-tag-leaves-its-sibling",
        ),
        pytest.param(
            {"only": ["inference-net"], "ignore": ["inference-net/mxfp4"]},
            {"inference-net/fast", "inference-net/us/fast"},
            id="measured-ignoring-a-variant-removes-its-regions",
        ),
        pytest.param(
            {"only": ["moonshotai"], "order": ["moonshotai/mxfp4"], "allow_fallbacks": False},
            {"moonshotai/mxfp4"},
            id="only-and-order-intersect-over-endpoints-never-spellings",
        ),
    ],
)
def test_a_pin_entry_is_read_in_openrouters_slug_grammar(pin, pool):
    assert _kimi_pool(pin) == pool


def _kimi_body(*tags_and_ceilings):
    """A live-shaped endpoints payload: each row's tag, real `service_tier`, and given ceiling."""
    return _endpoints_body(
        *(
            {
                **_endpoint(name=tag.partition("/")[0], context_length=ceiling),
                "tag": tag,
                "service_tier": _KIMI_ENDPOINTS[tag],
            }
            for tag, ceiling in tags_and_ceilings
        )
    )


def test_a_full_tag_pin_reads_the_real_ceiling_through_the_sdk(router, caplog):
    """The incident: both pinned Kimi endpoints advertise 1,048,576 and the agent budgeted 128K."""
    router.get(f"{BASE_URL}/models/{_KIMI}/endpoints").mock(
        return_value=httpx.Response(
            200,
            json=_kimi_body(
                ("deepinfra/bf16", 1_048_576),
                ("moonshotai/mxfp4", 1_048_576),
                ("moonshotai/highspeed", 1_048_576),
            ),
        )
    )
    provider = _provider(
        model=_KIMI,
        provider={"only": ["deepinfra/bf16", "moonshotai/mxfp4"], "allow_fallbacks": True},
    )

    with caplog.at_level("WARNING", logger="basecradle_harness"):
        assert provider.context_limit() == 1_048_576

    assert "leaves none" not in caplog.text


def test_a_full_tag_pin_narrows_the_ceiling_to_the_endpoints_it_names(router):
    router.get(f"{BASE_URL}/models/{_KIMI}/endpoints").mock(
        return_value=httpx.Response(
            200,
            json=_kimi_body(
                ("moonshotai/mxfp4", 524_288),
                ("moonshotai/highspeed", 1_048_576),
            ),
        )
    )

    # The sibling priority endpoint is larger here, so a leading-segment match would report its
    # ceiling for an agent that excluded it by writing the full tag.
    assert (
        _provider(model=_KIMI, provider={"only": ["moonshotai/mxfp4"]}).context_limit() == 524_288
    )


def test_the_tier_alias_reads_the_sdks_own_service_tier_field(router):
    """Only a real SDK-marshalled endpoint proves the field the alias reads is the one on the wire."""
    router.get(f"{BASE_URL}/models/{_KIMI}/endpoints").mock(
        return_value=httpx.Response(
            200,
            json=_kimi_body(
                ("moonshotai/mxfp4", 1_048_576),
                ("moonshotai/highspeed", 524_288),
            ),
        )
    )

    # The standard sibling is the larger one, so admitting it here would be seen in the answer.
    assert (
        _provider(model=_KIMI, provider={"only": ["moonshotai/priority"]}).context_limit()
        == 524_288
    )


def test_a_bare_string_pin_is_not_read_as_a_list_of_characters(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    # `only: "streamlake"` is a plausible operator typo. Iterating the string would produce a set of
    # single characters matching no endpoint, narrowing the pool to nothing — so a malformed
    # preference is ignored and the pool stays whole.
    assert _provider(provider={"only": "streamlake"}).context_limit() == 1_048_576


def test_routing_preferences_the_ceiling_cannot_read_leave_the_pool_whole(router):
    router.get(ENDPOINTS_URL).mock(return_value=httpx.Response(200, json=_pooled_body()))

    # `sort`, `max_price`, `quantizations`, … also shape routing, and this endpoint list cannot be
    # filtered on them honestly. Guessing would be a local table of assumptions about a vendor's
    # routing — the thing this adapter refuses to keep.
    assert _provider(provider={"sort": "price"}).context_limit() == 1_048_576


def test_an_unreachable_endpoints_api_degrades_to_no_answer(router):
    router.get(ENDPOINTS_URL).mock(side_effect=httpx.ConnectError("no route to host"))

    # `retries_disabled` for the same reason the production adapter passes `retry_config=None`: the
    # SDK's Speakeasy default backs off for up to an hour on a transport failure, which would hang
    # a wake (and, here, the test run) far past its timeout.
    # No answer → the budget falls to its conservative floor. A metadata read never breaks a wake.
    assert _provider(retries_disabled=True).context_limit() is None


# === supports_vision — the per-model vision gate the asset-wake reads (issue #228) ============
#
# OpenRouter serves a model's real ``architecture.input_modalities`` — the same authoritative field
# that told us ``z-ai/glm-5.2`` is text-only. The adapter reads it (through the real SDK's
# ``models.get``, path ``/model/{author}/{slug}``) so the wake can swap a posted image for its text
# description instead of shipping pixels a text-only endpoint 404s on.

MODEL_URL = f"{BASE_URL}/model/z-ai/glm-5.2"


def _model_body(input_modalities):
    """A `models.get` response body the real ``openrouter`` SDK's ``Model`` accepts.

    Only ``architecture.input_modalities`` is under test; the rest are the SDK's required fields,
    mirrored from a real ``z-ai/glm-5.2`` response so the test drives the actual SDK marshalling
    (respx patches its transport) rather than a hand-rolled double.
    """
    return {
        "data": {
            "id": MODEL,
            "canonical_slug": "z-ai/glm-5.2-20260616",
            "name": "Z.ai: GLM 5.2",
            "created": 1781631930,
            "description": "GLM 5.2.",
            "context_length": 1048576,
            "architecture": {
                "modality": "text->text",
                "input_modalities": list(input_modalities),
                "output_modalities": ["text"],
                "tokenizer": "Other",
                "instruct_type": None,
            },
            "pricing": {"prompt": "0.00000091", "completion": "0.00000286"},
            "top_provider": {
                "context_length": 1024000,
                "max_completion_tokens": 128000,
                "is_moderated": False,
            },
            "per_request_limits": None,
            "supported_parameters": ["tools", "reasoning"],
            "default_parameters": {"temperature": 1, "top_p": 0.95},
            "supported_voices": None,
            "links": {"details": "/api/v1/models/z-ai/glm-5.2-20260616/endpoints"},
            # Required by the SDK's `Model` as of 1.3.127 (absent in 1.3.94), and served by the live
            # API. Without it the SDK refuses the whole record and every read here is None (#828).
            "endpoints": [
                "/api/v1/chat/completions",
                "/api/v1/completions",
                "/api/v1/messages",
                "/api/v1/responses",
            ],
        }
    }


def test_supports_vision_is_true_for_a_model_that_takes_image_input(router):
    router.get(MODEL_URL).mock(
        return_value=httpx.Response(200, json=_model_body(["image", "text", "file"]))
    )
    assert _provider().supports_vision() is True


def test_supports_vision_is_false_for_a_text_only_model(router):
    """The reachable case: ``z-ai/glm-5.2`` is genuinely ``input_modalities: ["text"]``."""
    router.get(MODEL_URL).mock(return_value=httpx.Response(200, json=_model_body(["text"])))
    assert _provider().supports_vision() is False


def test_supports_vision_is_none_when_the_metadata_is_unreadable(router):
    """A metadata read never breaks a wake — an unreachable models API is *unknown*, not "no vision".

    ``None`` is what makes the wake's gate fail *open* (`model_sees_images`), so a hiccup shows the
    image rather than silently withholding it from a vision-capable agent.
    """
    router.get(MODEL_URL).mock(side_effect=httpx.ConnectError("no route to host"))
    assert _provider(retries_disabled=True).supports_vision() is None


def test_supports_vision_is_memoized_after_a_definite_answer(router):
    """A model's modality doesn't change mid-process, so a known answer is read from OpenRouter once."""
    route = router.get(MODEL_URL).mock(return_value=httpx.Response(200, json=_model_body(["text"])))
    provider = _provider()
    assert provider.supports_vision() is False
    assert provider.supports_vision() is False
    assert route.call_count == 1  # the second call is served from the memo, not a second HTTP read


def test_supports_vision_retries_after_an_inconclusive_read(router):
    """An inconclusive read leaves the memo ``None`` and retries — a one-time hiccup never sticks.

    This is why the memo is keyed on ``None`` rather than a sentinel: a transient failure must not
    permanently disable the gate in the router's long-lived per-agent process.
    """
    route = router.get(MODEL_URL).mock(
        side_effect=[
            httpx.Response(503, json={"error": {"message": "upstream", "code": 503}}),
            httpx.Response(200, json=_model_body(["text"])),
        ]
    )
    provider = _provider(retries_disabled=True)
    assert provider.supports_vision() is None  # first read failed → unknown
    assert provider.supports_vision() is False  # retried, and this one answered
    assert route.call_count == 2


def test_supports_vision_strips_the_routing_variant(router):
    """``z-ai/glm-5.2:free`` selects routing, not a different model — the models API keys on the bare
    slug and would 404 on the suffix, silently reading a real model as unknown (as `context_limit`)."""
    router.get(MODEL_URL).mock(return_value=httpx.Response(200, json=_model_body(["text"])))
    client = OpenRouter(api_key=FAKE_KEY, server_url=BASE_URL)
    provider = OpenRouterProvider("z-ai/glm-5.2:free", client=client, base_url=BASE_URL)
    assert provider.supports_vision() is False  # the ``:free`` suffix came off before the lookup


def test_supports_vision_is_none_for_a_malformed_model_id():
    """A model id without the ``author/slug`` shape can't be looked up — unknown, and no HTTP call."""
    client = OpenRouter(api_key=FAKE_KEY, server_url=BASE_URL)
    provider = OpenRouterProvider("just-a-name", client=client, base_url=BASE_URL)
    assert provider.supports_vision() is None


# === supports_video — the same metadata, one modality over (issue #471) =======================


def test_supports_video_is_true_for_a_model_that_declares_video_input(router):
    router.get(MODEL_URL).mock(
        return_value=httpx.Response(200, json=_model_body(["text", "image", "video"]))
    )
    assert _provider().supports_video() is True


def test_supports_video_is_false_for_a_vision_only_model(router):
    """The common case, and the one the frames tier exists for: images yes, video no."""
    router.get(MODEL_URL).mock(
        return_value=httpx.Response(200, json=_model_body(["text", "image"]))
    )
    provider = _provider()
    assert provider.supports_video() is False
    assert provider.supports_vision() is True


def test_supports_video_is_none_when_the_metadata_is_unreadable(router):
    """Unknown, not "no" — and the gate above turns unknown into frames, never a video part."""
    router.get(MODEL_URL).mock(
        return_value=httpx.Response(503, json={"error": {"message": "upstream", "code": 503}})
    )
    assert _provider(retries_disabled=True).supports_video() is None


def test_supports_video_is_memoized_after_a_definite_answer(router):
    route = router.get(MODEL_URL).mock(
        return_value=httpx.Response(200, json=_model_body(["text", "image"]))
    )
    provider = _provider()
    assert provider.supports_video() is False
    assert provider.supports_video() is False
    assert route.call_count == 1


def test_the_two_modality_memos_are_independent(router):
    """Vision and video are separate memos over the same field — one must not answer for the other."""
    route = router.get(MODEL_URL).mock(
        return_value=httpx.Response(200, json=_model_body(["text", "image"]))
    )
    provider = _provider()
    assert provider.supports_vision() is True
    assert provider.supports_video() is False
    assert route.call_count == 2  # one read each; neither memo is filled by the other's answer


def test_supports_video_strips_the_routing_variant(router):
    router.get(MODEL_URL).mock(
        return_value=httpx.Response(200, json=_model_body(["text", "image", "video"]))
    )
    client = OpenRouter(api_key=FAKE_KEY, server_url=BASE_URL)
    provider = OpenRouterProvider("z-ai/glm-5.2:free", client=client, base_url=BASE_URL)
    assert provider.supports_video() is True


def test_an_over_length_400_maps_to_the_context_length_error(router):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "message": "This endpoint's maximum context length is 101376 tokens.",
                    "code": 400,
                }
            },
        )
    )
    provider = _provider(retries_disabled=True)

    with pytest.raises(ProviderContextLengthError) as exc:
        provider.chat([Message.user("Hi")])

    # Deterministic, not transient: it is classed apart so the session compacts and retries once,
    # rather than re-sending the same doomed request on every wake forever.
    assert exc.value.status_code == 400
    assert isinstance(exc.value, ProviderAPIError)
    provider.close()


def test_an_ordinary_400_is_not_mistaken_for_the_wall(router):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "Invalid tool schema", "code": 400}}
        )
    )
    provider = _provider(retries_disabled=True)

    with pytest.raises(ProviderAPIError) as exc:
        provider.chat([Message.user("Hi")])

    assert not isinstance(exc.value, ProviderContextLengthError)
    provider.close()


# === issue #488: the finish reason reaches the caller that has to judge the answer ===


def test_the_finish_reason_is_recorded_for_a_capturing_caller(router):
    """A truncated answer is only detectable if the adapter passes the vendor's own word along.

    It never reaches the `llm` line — the line says `reason=truncated` instead — so the only proof
    it left the adapter is a `capture_llm_call` caller reading it back, which is exactly the seam
    the describer uses (issue #488).
    """
    from basecradle_harness._observability import capture_llm_call

    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, json=completion(content="First frame: a poster", finish_reason="length")
        )
    )
    provider = _provider()

    with capture_llm_call() as call:
        provider.chat([Message.user("describe it")])

    assert call.finish_reason == "length"
    provider.close()


def test_the_last_finish_reason_is_remembered_for_the_delivery_guarantee(router):
    """Issue #490: the same read, kept on the adapter where the **engine** can reach it.

    `capture_llm_call` is a non-brain caller's seam; the engine needs the fact without taking the
    brain's own `llm` line away from the adapter, so it rides beside `last_tokens_in`.
    """
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, json=completion(content="Half a sen", finish_reason="length")
        )
    )
    provider = _provider()

    assert provider.last_finish_reason is None  # nothing to report before the first call
    provider.chat([Message.user("write me an essay")])

    assert provider.last_finish_reason == "length"
    provider.close()


def test_an_ordinary_stop_is_remembered_on_the_adapter_too(router):
    """The negative half: an ordinary turn records ``stop``, which `truncated` reads as False."""
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="ok")))
    provider = _provider()

    provider.chat([Message.user("hi")])

    assert provider.last_finish_reason == "stop"
    provider.close()


def test_an_ordinary_stop_is_recorded_as_itself(router):
    """Nothing is normalized: the caller decides what a vendor's word means, not the adapter."""
    from basecradle_harness._observability import capture_llm_call

    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="ok")))
    provider = _provider()

    with capture_llm_call() as call:
        provider.chat([Message.user("hi")])

    assert call.finish_reason == "stop"
    provider.close()
