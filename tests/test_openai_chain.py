"""Inside one wake, OpenAI continues its own stored response (issue #1099).

A Responses step that searched or ran code keeps what it found only in OpenAI's stored response;
sent back as text and calls, the next step could not see it and searched again. So the adapter
continues its last reply with ``previous_response_id`` and sends only what is new, when it can
prove the input still opens with exactly what that reply answered, and otherwise sends the whole
conversation as it always did.

Every assertion reads the request the real SDK put on the (mocked) wire, because this capability's
whole job is to put bytes there (issue #433).
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace

import httpx
import pytest

from basecradle_harness import Engine, Message, OpenAIProvider, Tool, ToolRegistry
from basecradle_harness._basecradle import _OWNED_OPENAI
from basecradle_harness._exceptions import ProviderAPIError

from .conftest import (
    FAKE_KEY,
    out_function_call,
    out_message,
    out_web_search_call,
    responses_body,
)

OPENAI = "https://api.openai.com/v1"
URL = f"{OPENAI}/responses"
MODEL = "gpt-6.2-sol"
FIRST = "resp_0193a8e2c47d7b1f9e2a61c4d58f0b3a"
SECOND = "resp_0193a8e2d10f7c29a4b85e3f61d27c90"
THIRD = "resp_0193a8e2e6a47d03b9c1f2a87e45d618"


class RecordTool(Tool):
    name = "record"
    description = "Records a value."
    parameters = {"type": "object", "properties": {"value": {"type": "string"}}}

    def __init__(self):
        self.calls = 0

    def run(self, value=""):
        self.calls += 1
        return "recorded"


def body(response_id, *output):
    return {**responses_body(*output), "id": response_id, "model": MODEL}


def searched_then_called(response_id=FIRST, call_id="call_0193a8e2"):
    return body(
        response_id,
        out_web_search_call(query="newest openai package"),
        out_function_call(call_id=call_id, name="record", arguments={"value": "3.65.0"}),
    )


def answered(response_id=SECOND, text="Recorded 3.65.0."):
    return body(response_id, out_message(text))


def provider(**kwargs):
    kwargs.setdefault("base_url", OPENAI)
    return OpenAIProvider(model=MODEL, api_key=FAKE_KEY, max_retries=0, **kwargs)


def sent(route, index):
    return json.loads(route.calls[index].request.content)


def bodies(router, *responses):
    return router.post(URL).mock(side_effect=[httpx.Response(200, json=r) for r in responses])


def conversation():
    return [Message.system("You are Nova."), Message.user("Find the newest openai version.")]


def continue_after(messages, reply, *, result="recorded"):
    """`messages` with `reply`, its tool result and a step note appended, as the engine does."""
    messages.append(reply)
    for call in reply.tool_calls:
        messages.append(Message.tool(tool_call_id=call.id, content=result))
    messages.append(Message.system("Step 2 of 24."))
    return messages


# --- the chain ------------------------------------------------------------------------------------


def test_a_second_step_sends_only_what_is_new_and_the_id(router):
    route = bodies(router, searched_then_called(), answered())
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)

    adapter.chat(continue_after(messages, reply))

    first, second = sent(route, 0), sent(route, 1)
    assert "previous_response_id" not in first
    assert len(first["input"]) == 2
    assert second["previous_response_id"] == FIRST
    assert second["input"] == [
        {"type": "function_call_output", "call_id": "call_0193a8e2", "output": "recorded"},
        {"role": "developer", "content": "Step 2 of 24."},
    ]
    # Everything else is sent as on any call: the model, the tools are not carried by the id.
    assert second["model"] == MODEL
    adapter.close()


def test_the_chain_follows_each_answer(router):
    route = bodies(
        router,
        searched_then_called(FIRST, "call_one"),
        searched_then_called(SECOND, "call_two"),
        answered(THIRD),
    )
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)
    reply = adapter.chat(continue_after(messages, reply))
    adapter.chat(continue_after(messages, reply))

    assert sent(route, 2)["previous_response_id"] == SECOND
    assert [item.get("call_id") for item in sent(route, 2)["input"]] == ["call_two", None]
    adapter.close()


def test_a_changed_earlier_turn_sends_everything(router):
    route = bodies(router, searched_then_called(), answered())
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)
    continue_after(messages, reply)
    messages[1] = Message.user("Find the newest openai version, please.")

    adapter.chat(messages)

    second = sent(route, 1)
    assert "previous_response_id" not in second
    assert len(second["input"]) == 5
    adapter.close()


def test_a_compacted_conversation_without_the_reply_sends_everything(router):
    route = bodies(router, searched_then_called(), answered())
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)
    continue_after(messages, reply)

    adapter.chat(
        [messages[0], Message.user("[summary] searched and recorded 3.65.0"), messages[-1]]
    )

    assert "previous_response_id" not in sent(route, 1)
    adapter.close()


def test_a_reply_whose_call_id_was_renamed_sends_everything(router):
    """The engine renames a repeated call id (issue #578); the stored call keeps OpenAI's."""
    route = bodies(router, searched_then_called(), answered())
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)
    reply.tool_calls[0].id = "call_0193a8e2-2"

    adapter.chat(continue_after(messages, reply))

    assert "previous_response_id" not in sent(route, 1)
    adapter.close()


def test_a_copy_of_the_reply_is_not_the_reply(router):
    """Found by identity: an equal turn from another session never continues this one's chain."""
    route = bodies(router, searched_then_called(), answered())
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)
    copy = replace(reply)
    assert copy == reply

    adapter.chat(continue_after(conversation(), copy))

    assert "previous_response_id" not in sent(route, 1)
    adapter.close()


def test_a_new_adapter_sends_everything(router):
    """The id is never written down: the next wake, or one resumed after a crash, sends whole."""
    route = bodies(router, searched_then_called(), answered())
    messages = conversation()
    reply = provider().chat(messages)

    provider().chat(continue_after(messages, reply))

    assert "previous_response_id" not in sent(route, 1)
    assert len(sent(route, 1)["input"]) == 5


def test_a_reply_with_nothing_after_it_is_sent_whole(router):
    route = bodies(router, answered(FIRST), answered(SECOND))
    adapter = provider()
    messages = conversation()
    messages.append(adapter.chat(messages))

    adapter.chat(messages)

    assert "previous_response_id" not in sent(route, 1)
    adapter.close()


def test_the_timeout_is_fitted_on_the_whole_conversation(router):
    """The tail is a few hundred characters; the budget is the whole conversation's, chained or not.

    The opening turn is long enough that the whole conversation's fit is minutes above the tail's,
    so a fit on the tail alone would read a different budget.
    """
    bodies(router, searched_then_called(), answered(), searched_then_called(THIRD), answered())
    long = [Message.system("You are Nova."), Message.user("Read this. " + "x" * 400_000)]
    chained, whole, tail_only = provider(), provider(), provider()
    messages = list(long)
    reply = chained.chat(messages)
    continue_after(messages, reply)
    chained.chat(messages)
    whole.chat(list(long))
    whole.chat(messages)

    assert chained.last_timeout == whole.last_timeout
    tail_only._timeout_args(messages[2:], None)
    assert tail_only.last_timeout < whole.last_timeout
    for adapter in (chained, whole, tail_only):
        adapter.close()


# --- a refused id ---------------------------------------------------------------------------------

REFUSALS = [
    {
        "message": f"Previous response with id '{FIRST}' not found.",
        "type": "invalid_request_error",
        "param": "previous_response_id",
        "code": "previous_response_not_found",
    },
    {
        "code": "previous_response_not_persisted",
        "message": f"Previous response with id '{FIRST}' was not persisted and cannot be continued.",
        "param": "previous_response_id",
        "type": "invalid_request_error",
    },
]


@pytest.mark.parametrize("error", REFUSALS, ids=["not_found", "not_persisted"])
def test_a_refused_id_sends_the_step_once_in_full_and_stops_chaining(router, caplog, error):
    route = router.post(URL).mock(
        side_effect=[
            httpx.Response(200, json=searched_then_called()),
            httpx.Response(400, json={"error": error}),
            httpx.Response(200, json=searched_then_called(SECOND, "call_two")),
            httpx.Response(200, json=answered(THIRD)),
        ]
    )
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)
    caplog.set_level(logging.WARNING, logger="basecradle_harness")

    reply = adapter.chat(continue_after(messages, reply))
    adapter.chat(continue_after(messages, reply))

    assert sent(route, 1)["previous_response_id"] == FIRST
    assert "previous_response_id" not in sent(route, 2)
    # The same step, whole: the opening turns, the reply, its result and the step note.
    first = sent(route, 0)["input"]
    assert sent(route, 2)["input"][: len(first)] == first
    assert sent(route, 2)["input"][3:] == sent(route, 1)["input"]
    assert len(sent(route, 2)["input"]) == 5
    assert "previous_response_id" not in sent(route, 3)
    refused = [r.getMessage() for r in caplog.records if "stored response" in r.getMessage()]
    assert len(refused) == 1
    assert refused[0].startswith(f"OpenAI would not continue stored response {FIRST} (")
    adapter.close()


def test_any_other_error_on_a_chained_step_is_raised_as_it_always_was(router):
    router.post(URL).mock(
        side_effect=[
            httpx.Response(200, json=searched_then_called()),
            httpx.Response(
                400,
                json={"error": {"message": "Unknown parameter.", "param": "temperature"}},
            ),
        ]
    )
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)

    with pytest.raises(ProviderAPIError):
        adapter.chat(continue_after(messages, reply))
    adapter.close()


def test_a_wake_goes_on_through_a_refused_id(router):
    tool = RecordTool()
    registry = ToolRegistry()
    registry.register(tool)
    route = router.post(URL).mock(
        side_effect=[
            httpx.Response(200, json=searched_then_called()),
            httpx.Response(400, json={"error": REFUSALS[0]}),
            httpx.Response(200, json=answered()),
        ]
    )
    engine = Engine(provider(), registry)

    final = engine.run(conversation())

    assert final.content == "Recorded 3.65.0."
    assert tool.calls == 1
    assert len(route.calls) == 3
    assert sent(route, 1)["previous_response_id"] == FIRST
    assert "previous_response_id" not in sent(route, 2)
    first = sent(route, 0)["input"]
    assert sent(route, 2)["input"][: len(first)] == first


def test_a_chained_step_past_the_window_is_sent_once_in_full(router, caplog):
    """The chain carries the search text and reasoning the transcript does not, so it can outgrow
    the window before the transcript does; the step is then sent whole, never failed."""
    route = router.post(URL).mock(
        side_effect=[
            httpx.Response(200, json=searched_then_called()),
            httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Your input exceeds the context window of this model.",
                        "type": "invalid_request_error",
                        "param": "input",
                        "code": "context_length_exceeded",
                    }
                },
            ),
            httpx.Response(200, json=answered()),
        ]
    )
    adapter = provider()
    messages = conversation()
    reply = adapter.chat(messages)
    caplog.set_level(logging.WARNING, logger="basecradle_harness")

    assert adapter.chat(continue_after(messages, reply)).content == "Recorded 3.65.0."

    assert sent(route, 1)["previous_response_id"] == FIRST
    assert "previous_response_id" not in sent(route, 2)
    assert len(sent(route, 2)["input"]) == 5
    assert [r for r in caplog.records if "stored response" in r.getMessage()]
    adapter.close()


def test_a_whole_send_past_the_window_is_raised_as_it_always_was(router):
    from basecradle_harness._exceptions import ProviderContextLengthError

    router.post(URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "message": "Your input exceeds the context window of this model.",
                    "code": "context_length_exceeded",
                }
            },
        )
    )
    with pytest.raises(ProviderContextLengthError):
        provider().chat(conversation())


# --- what the engine appends lands after the reply --------------------------------------------


def test_through_the_engine_the_step_note_and_the_record_ride_the_tail(router):
    """The engine's step note and the reply's server-tool record both follow the reply (#727)."""
    tool = RecordTool()
    registry = ToolRegistry()
    registry.register(tool)
    route = bodies(router, searched_then_called(), answered())
    engine = Engine(provider(), registry)

    engine.run(conversation())

    second = sent(route, 1)
    assert second["previous_response_id"] == FIRST
    kinds = [item.get("type") or item["role"] for item in second["input"]]
    assert kinds == ["function_call_output", "developer", "developer"]
    record, note = second["input"][1]["content"], second["input"][2]["content"]
    assert "web_search" in record
    assert "Step 2 of" in note
    assert tool.calls == 1


# --- only OpenAI itself ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vendor", "base_url", "surface"),
    [
        ("openai", "https://api.openai.test/v1", "responses"),
        ("openai", "https://eu.api.openai.com/v1", "responses"),
        ("xai", OPENAI, "responses"),
        ("refuseless", OPENAI, "responses"),
        ("acme-inference", OPENAI, "responses"),
    ],
)
def test_no_other_endpoint_is_sent_a_chain(router, vendor, base_url, surface):
    route = router.post(f"{base_url}/responses").mock(
        side_effect=[
            httpx.Response(200, json=searched_then_called()),
            httpx.Response(200, json=answered()),
        ]
    )
    adapter = provider(provider=vendor, base_url=base_url, surface=surface)
    messages = conversation()
    reply = adapter.chat(messages)

    adapter.chat(continue_after(messages, reply))

    assert "previous_response_id" not in sent(route, 1)
    assert sent(route, 1)["input"][:2] == sent(route, 0)["input"]
    assert len(sent(route, 1)["input"]) == 5
    adapter.close()


@pytest.mark.parametrize(
    "tuning",
    [{"store": False}, {"extra_body": {"store": False}}, {"conversation": "conv_0193a8e2"}],
    ids=["store_false", "store_false_in_extra_body", "conversation"],
)
def test_a_caller_that_stores_nothing_or_names_a_conversation_never_chains(router, tuning):
    route = bodies(router, searched_then_called(), answered())
    adapter = provider(**tuning)
    messages = conversation()
    reply = adapter.chat(messages)

    adapter.chat(continue_after(messages, reply))

    assert "previous_response_id" not in sent(route, 1)
    adapter.close()


def test_the_config_layer_owns_the_chain_fields():
    assert {"previous_response_id", "conversation"} <= _OWNED_OPENAI


# --- through the config layer ---------------------------------------------------------------------


@pytest.fixture
def openai_env(monkeypatch, tmp_path):
    """An OpenAI agent as a wake builds it, with a config home of its own for model_params.json."""
    monkeypatch.setenv("AI_PROVIDER", "openai")
    monkeypatch.setenv("AI_SDK", "openai")
    monkeypatch.setenv("AI_MODEL", MODEL)
    monkeypatch.setenv("AI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("BASECRADLE_CONFIG_HOME", str(tmp_path))
    for var in ("AI_SDK_SURFACE", "AI_BASE_URL", "AI_SYSTEM_TURNS"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _built(home, params):
    from basecradle_harness._basecradle import _config_from_env, _provider_from_config

    if params is not None:
        (home / "model_params.json").write_text(json.dumps(params))
    return _provider_from_config(*_config_from_env(), default_output_tokens=32768)


@pytest.mark.parametrize(
    ("params", "chains"),
    [
        (None, True),
        ({"store": False}, False),
        ({"extra_body": {"store": False}}, False),
        ({"previous_response_id": "resp_0193a8e2f00d7e11a2b3c4d5e6f70819"}, True),
    ],
    ids=["no_tuning", "store_false", "store_false_in_extra_body", "a_fixed_id_is_dropped"],
)
def test_a_wakes_openai_brain_chains_unless_its_tuning_stores_nothing(
    router, openai_env, params, chains
):
    route = bodies(router, searched_then_called(), answered())
    adapter = _built(openai_env, params)
    messages = conversation()
    reply = adapter.chat(messages)

    adapter.chat(continue_after(messages, reply))

    # A fixed id in the tuning is never sent: the first call carries none.
    assert "previous_response_id" not in sent(route, 0)
    assert ("previous_response_id" in sent(route, 1)) is chains
    if chains:
        assert sent(route, 1)["previous_response_id"] == FIRST
    adapter.close()


def test_a_chain_holds_when_the_model_takes_system_turns_only_before_a_user_turn(router):
    """``AI_SYSTEM_TURNS=before_user`` relabels the step note, the same way on every call."""
    route = bodies(router, searched_then_called(), answered())
    adapter = provider(system_turns="before_user")
    messages = conversation()
    messages.append(Message.system("Step 1 of 24."))
    reply = adapter.chat(messages)

    adapter.chat(continue_after(messages, reply))

    assert sent(route, 0)["input"][-1]["role"] == "user"
    assert sent(route, 1)["previous_response_id"] == FIRST
    assert [item.get("role") for item in sent(route, 1)["input"]] == [None, "user"]
    adapter.close()
