"""Live smoke for the ``openai`` SDK adapter (`OpenAIProvider`) — issue #410.

The offline suite mocks the HTTP **transport**, which is precisely the thing ``openai`` 3.0
changed: the SDK moved to HTTPX2, and with it to the operating system's TLS trust store rather
than ``certifi``'s. A mocked transport cannot fail on a certificate it never verifies, so the
suite that intercepts the wire is structurally blind to the one class of breakage this bump
could cause on a real box — and it stayed green through the whole migration while a live call
was the only thing that could answer the question.

So this hits ``api.openai.com`` for real: one turn, on the surface @jt actually runs
(``responses``), proving the SDK path end to end — TLS handshake, request shape, parsed reply.
It is an explicitly-marked **live** job (`@pytest.mark.live`), deselected from the default
offline run by ``addopts = -m 'not live'`` and skipped when no key is present. Run it
deliberately::

    AI_API_KEY=sk-... uv run pytest -m live tests/test_openai_live.py -v

**The key is this suite's own, and that is the point** (issue #441). It is a dedicated OpenAI key
named *Harness Live Test*, on the laptop as ``AI_PROVIDER_API_KEY`` in
``~/.config/basecradle/harness-test.env``; export it as ``AI_API_KEY`` to run this. It is **not**
@jt's key, and must never be seeded from one again: this env file used to hold a *copy* of @jt's
runtime key, so rotating his box's credential silently killed this suite. Two consumers sharing one
credential is the defect — @origin's ruling on #441 is one key per consumer, the same per-consumer
isolation the fleet's per-agent keys already follow.

**Something runs this on a schedule now, and a SKIP is RED** (issue #443). Nothing did before:
``-m 'not live'`` hides it from every default run and from CI, and it skips itself green with no
key — so the suite had three states, *passed* / *skipped* / *never invoked*, and from outside the
box the last two look exactly like the first. The dead key above went unnoticed for an unknown
period for precisely that reason. The trigger is a NOC prober (``basecradle-noc#563``): weekly on
green, daily on red, cloning the tip of ``main`` and running this file's own invocation with a
**third** dedicated key that lives only on the NOC box. Its verdict is read off a JUnit report
rather than ``returncode`` — pytest exits **0** when every collected test skips, so an absent key is
byte-identical to a pass at the process boundary — and a run reporting ``skipped > 0`` is a failure
there, per this suite's non-negotiable.

Two consequences for anyone editing this file. **The path and the marker are a cross-repo
contract**: the prober selects ``-m live tests/test_openai_live.py``, so renaming either makes it
collect zero tests, which it reads as *never invoked* and calls red — correct and loud, but tell the
NOC rather than leaving it to fire. And **the assertions stay ours** — the NOC deliberately runs
this suite instead of re-implementing it, so what this file proves is what gets proven on a cadence,
and adding a case here needs no coordination at all.

The other four live suites have the same trigger now (issue #450): the prober grew from this one
pinned path into a **registry** of five arms — ``openai`` (this file), ``xai``, ``openrouter``,
``xai-account``, ``openrouter-account`` — each with its own dedicated key, its own freshness clock,
and its own ``armed`` flag, since four keys do not arrive as one event.
"""

from __future__ import annotations

import logging
import os

import pytest

from basecradle_harness import Message, OpenAIProvider
from tests._line_expectations import (
    assert_direct_call,
    assert_priced_fee,
    assert_server_tool_line,
    fields_of,
)

pytestmark = pytest.mark.live

KEY = os.environ.get("AI_API_KEY")
MODEL = "gpt-5.4-mini"


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_real_turn_reaches_openai_over_the_sdks_own_transport():
    """A real Responses turn answers, and the token count comes back from the live endpoint.

    Asserted on the **value**, not the presence: an empty reply or a ``tokens_in`` of ``None``
    would both satisfy "it didn't raise" while meaning the call never really landed.
    """
    provider = OpenAIProvider(model=MODEL, api_key=KEY, surface="responses", max_retries=0)
    try:
        reply = provider.chat([Message.user("Reply with exactly: pong")])
    finally:
        provider.close()

    assert reply.role == "assistant"
    assert "pong" in (reply.content or "").lower()
    assert provider.last_tokens_in and provider.last_tokens_in > 0


@pytest.mark.parametrize("surface", ["responses", "chat"])
@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_openai_accepts_the_cache_affinity_key_on_both_surfaces(surface):
    """The live half of issue #435: OpenAI really takes ``prompt_cache_key``, on both surfaces.

    The offline tests prove the field leaves the process on the real request body — respx reads
    the actual bytes — but only the endpoint can say whether it is *accepted*. That distinction is
    the whole cost of getting this wrong: an unknown top-level field is a 400 on every wake, which
    is a silent agent rather than a missed discount.

    Deliberately an **acceptance** probe, not a hit-rate one. A cache read needs a prefix over a
    thousand tokens and two calls close together, and the answer would be a measurement with a date
    on it — the standing rule is that ``cached_tokens=`` on a real agent's log line is the authority
    for that, never a test (`_caching`).
    """
    provider = OpenAIProvider(model=MODEL, api_key=KEY, surface=surface, max_retries=0)
    provider.bind_conversation("timeline:019f6e71-2a12-7b69-a204-0fec1497b9c2")
    try:
        reply = provider.chat([Message.user("Reply with exactly: pong")])
    finally:
        provider.close()

    assert "pong" in (reply.content or "").lower()
    assert provider.last_tokens_in and provider.last_tokens_in > 0


@pytest.mark.parametrize(("surface", "prefix"), [("responses", "resp_"), ("chat", "chatcmpl-")])
@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_the_live_line_names_the_call_by_openais_own_id(surface, prefix, caplog):
    """The line's ``generation_id=`` is the body's id for the call, on both surfaces (issue #634).

    By value: each surface's own prefix, which also tells it apart from the ``req_`` id OpenAI sends
    in ``x-request-id`` — a different id with a different use, never to be passed off as this one.
    On the Responses surface the id is looked up as well, through the API that stores responses by
    default, so the line is proved to name a call OpenAI can find.
    """
    provider = OpenAIProvider(model=MODEL, api_key=KEY, surface=surface, max_retries=0)
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            provider.chat([Message.user("Reply with exactly: pong")])
        line = next(
            r.getMessage() for r in caplog.records if r.getMessage().startswith("llm end provider=")
        )
        generation = fields_of(line).get("generation_id", "")
        assert generation.startswith(prefix), line
        if surface == "responses":
            assert provider._client.responses.retrieve(generation).id == generation
    finally:
        provider.close()


# --- the computed cost (issue #657) ------------------------------------------------------------
#
# OpenAI states no price, so the line's `cost=` is the harness's arithmetic over `_openai_rates`.
# Only the live endpoint can say whether the usage shapes that arithmetic reads are the ones OpenAI
# actually sends — the cache-write count, the Images split, the transcription duration — so each is
# checked here against a real response, by value: the line's figure must equal the table's own
# arithmetic over what OpenAI reported, rendered the way the line renders it — and the cache-write
# count is proven non-zero on a prompt long enough to be written, so a misspelt field cannot price
# every write as ordinary input and still pass.

FLEET_MODEL = "gpt-6.2-sol"


def _line(caplog, head):
    return next(m for m in (r.getMessage() for r in caplog.records) if m.startswith(head))


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_fleet_model_turn_logs_the_tables_arithmetic_as_its_cost(caplog):
    from basecradle_harness._observability import _money, capture_llm_call
    from basecradle_harness._openai_rates import call_cost, usage_of

    provider = OpenAIProvider(model=FLEET_MODEL, api_key=KEY, surface="responses", max_retries=0)
    try:
        with capture_llm_call() as call:
            provider.chat([Message.user("Reply with exactly: pong")])
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            provider.chat([Message.user("Reply with exactly: pong")])
    finally:
        provider.close()

    usage = usage_of(call.usage)
    assert usage is not None and usage.input > 0 and usage.output > 0
    expected = call_cost(FLEET_MODEL, usage)
    assert expected is not None and _money(call.cost) == _money(expected)
    # The contract's shape of a priced direct call (`tests/_line_expectations.py`, issue #904).
    assert_direct_call(
        _line(caplog, "llm end provider="), provider="openai", model=FLEET_MODEL, cost="computed"
    )


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_web_search_logs_one_priced_line_per_search_call(caplog):
    provider = OpenAIProvider(
        model=FLEET_MODEL,
        api_key=KEY,
        surface="responses",
        max_retries=0,
        builtin_tools=["web_search"],
    )
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            provider.chat(
                [Message.user("Search the web: what is today's top headline on bbc.com? One line.")]
            )
    finally:
        provider.close()

    line = _line(caplog, "tool end name=web_search ")
    fields = assert_server_tool_line(
        line,
        name="web_search",
        provider="openai",
        model=FLEET_MODEL,
        kind="search.web",
        joins=fields_of(_line(caplog, "llm end "))["generation_id"],
        cost="computed",
    )
    # $10 per 1,000 *search* actions; a page read (``open_page``) is a use and not a billed search.
    searches = float(fields["cost"]) / 0.01
    assert searches == pytest.approx(round(searches)) and 1 <= round(searches) <= int(
        fields["count"]
    ), line


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_an_images_response_carries_the_usage_split_its_price_reads(caplog):
    """The Images API reports image and text input apart; without that split there is no price."""
    from openai import OpenAI

    from basecradle_harness._images import GenerateImageTool
    from basecradle_harness._openai_rates import image_cost

    client = OpenAI(api_key=KEY, max_retries=0)
    response = client.images.generate(
        model="gpt-image-2.5-flare", prompt="a small red dot", size="1024x1024", quality="low"
    )
    usage = response.usage
    assert usage is not None and usage.input_tokens_details.text_tokens > 0
    assert usage.output_tokens > 0
    assert image_cost("gpt-image-2.5-flare", usage.model_dump()) is not None
    # The tool's own reading of the live response prices it and states no gap (issue #880).
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        cost, gap = GenerateImageTool(api_key=KEY)._cost(response)
    assert cost is not None and gap is None
    assert not [r for r in caplog.records if r.getMessage().startswith("cost unpriced ")]


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_transcription_reports_the_duration_its_price_reads():
    """gpt-transcribe is priced per minute, from the duration the response states."""
    import io
    import struct
    import wave

    from openai import OpenAI

    from basecradle_harness._audio import Transcriber
    from basecradle_harness._observability import tool_meter
    from basecradle_harness._openai_rates import transcription_cost

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:  # two seconds of a quiet tone, 16 kHz mono
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(b"".join(struct.pack("<h", (i % 40) * 50) for i in range(32_000)))
    client = OpenAI(api_key=KEY, max_retries=0)
    response = client.audio.transcriptions.create(
        model="gpt-transcribe", file=("tone.wav", buffer.getvalue(), "audio/wav")
    )
    usage = response.usage
    assert usage is not None and usage.type == "duration"
    assert usage.seconds == pytest.approx(2.0, abs=0.5)
    assert transcription_cost("gpt-transcribe", usage.model_dump()) == pytest.approx(
        usage.seconds / 60 * 0.0045
    )
    # Through the harness's own transcriber, the run's `tool` line is priced and names no gap
    # (issue #880).
    with tool_meter() as meter:
        Transcriber(api_key=KEY).transcribe(buffer.getvalue(), "tone.wav", "audio/wav", KEY)
    assert_priced_fee(meter.fields(), provider="openai", kind="audio.transcribe")


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_cache_write_is_reported_and_priced_at_the_write_rate():
    """A long, never-seen prefix is written to the cache, and OpenAI says so in the field we read.

    Unique per run (a fresh uuid leads the prompt), so no earlier run's cache can turn the write
    into a read. If OpenAI renamed ``cache_write_tokens``, `usage_of` would read 0 and this fails.
    """
    import uuid

    from basecradle_harness._observability import _money, capture_llm_call
    from basecradle_harness._openai_rates import RATES, Usage, call_cost, usage_of

    filler = " ".join(f"Clause {i}: the harness prices every call it can." for i in range(400))
    prompt = f"Run {uuid.uuid4()}. {filler}\n\nReply with exactly: pong"
    provider = OpenAIProvider(model=FLEET_MODEL, api_key=KEY, surface="responses", max_retries=0)
    try:
        with capture_llm_call() as call:
            provider.chat([Message.user(prompt)])
    finally:
        provider.close()

    usage = usage_of(call.usage)
    assert usage is not None and usage.cache_write > 0, call.usage
    assert _money(call.cost) == _money(call_cost(FLEET_MODEL, usage))
    as_plain_input = call_cost(
        FLEET_MODEL, Usage(input=usage.input, cached=usage.cached, output=usage.output)
    )
    tier = RATES[FLEET_MODEL].short
    assert call.cost - as_plain_input == pytest.approx(
        usage.cache_write * (tier.cache_write - tier.input) / 1e6
    )


# --- a wake continues OpenAI's stored response (issue #1099) --------------------------------------


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_step_after_a_search_runs_no_search_again(caplog):
    """A search, then the agent's own tool, then the answer: only the first step searches.

    Before the chain every later step was sent the search as text and calls, which never carries
    the page text the model read, so it searched again (12 of 12 in the issue's measurement). By
    value: every ``web_search`` line names the first call's ``generation_id``, and there are later
    calls for one to have named.
    """
    from basecradle_harness import Engine, Tool, ToolRegistry

    class Record(Tool):
        name = "record"
        description = "Records a version string."
        parameters = {
            "type": "object",
            "properties": {"version": {"type": "string"}},
            "required": ["version"],
        }
        calls = 0

        def run(self, version):
            Record.calls += 1
            return "recorded"

    registry = ToolRegistry()
    registry.register(Record())
    provider = OpenAIProvider(
        model=FLEET_MODEL,
        api_key=KEY,
        surface="responses",
        max_retries=0,
        builtin_tools=["web_search"],
    )
    prompt = (
        "Web search the newest version of the openai package on PyPI. Then call record with that "
        "version. After record answers, reply with one line stating the version again."
    )
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            Engine(provider, registry).run([Message.user(prompt)])
    finally:
        provider.close()

    lines = [r.getMessage() for r in caplog.records]
    calls = [fields_of(m)["generation_id"] for m in lines if m.startswith("llm end provider=")]
    searches = [
        fields_of(m)["generation_id"] for m in lines if m.startswith("tool end name=web_search ")
    ]
    assert len(calls) >= 2 and Record.calls == 1, lines
    assert searches and set(searches) == {calls[0]}, lines
    assert not [m for m in lines if "would not continue stored response" in m]


# --- hearing (issue #1122) ---------------------------------------------------------------------
#
# The question is one no transcript can answer: tones carry no words. Only a model that was handed
# the sound can say how many there are and which is highest.

HEARING_MODEL = "gpt-6.3-astra"
ASK = (
    "The recording is a series of separate steady tones with silence between them. Count them, and "
    "find which one is highest in pitch. Answer with exactly: COUNT=<number> HIGHEST=<its position>"
)


def _tones(*pitches, seconds=1.0, silence=1.0, rate=16_000):
    """A WAV of steady tones with a silence between each two, every tone faded in and out.

    The fades matter: measured on 2026-12-18 at ten calls a clip, tones cut off square were miscounted
    in two of twenty (the click at an edge reads as another sound), and these in none of twenty.
    """
    import array
    import io
    import math
    import wave

    samples = array.array("h")
    length, fade = int(seconds * rate), rate // 20
    for position, hertz in enumerate(pitches):
        if position:
            samples.extend([0] * int(silence * rate))
        samples.extend(
            int(
                9000
                * min(1, i / fade, (length - i) / fade)
                * math.sin(2 * math.pi * hertz * i / rate)
            )
            for i in range(length)
        )
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())
    return buffer.getvalue()


def _hearing_provider(**options):
    return OpenAIProvider(
        model=HEARING_MODEL,
        api_key=KEY,
        surface="responses",
        max_retries=0,
        reasoning={"effort": "low"},
        **options,
    )


@pytest.mark.parametrize(
    ("pitches", "answer"),
    [((330, 880, 220), "COUNT=3 HIGHEST=2"), ((262, 220, 330, 784), "COUNT=4 HIGHEST=4")],
)
@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_brain_hears_a_sound_it_made_and_opened_by_path(
    pitches, answer, tmp_path, monkeypatch, caplog
):
    """One turn: a tool writes the file, `listen` opens it by path, and the model says what it heard."""
    from basecradle_harness import AssetsTool, Engine, Tool, ToolRegistry
    from basecradle_harness._openai import audio_input_for

    monkeypatch.setenv("HOME", str(tmp_path))

    class Render(Tool):
        name = "render"
        description = "Renders the recording to take.wav in your home directory."
        parameters = {"type": "object", "properties": {}}

        def run(self):
            (tmp_path / "take.wav").write_bytes(_tones(*pitches))
            return "Wrote take.wav."

    tools = ToolRegistry()
    tools.register(Render())
    tools.register(
        AssetsTool(hears=audio_input_for("openai", "responses", HEARING_MODEL), home=True)
    )
    provider = _hearing_provider()
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            reply = Engine(provider, tools).run(
                [Message.user(f"Call render, then listen to take.wav by its path. {ASK}")]
            )
    finally:
        provider.close()

    assert answer in (reply.content or ""), reply.content
    assert "withheld" not in caplog.text


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_a_call_carrying_audio_is_billed_and_priced_at_the_published_rate(caplog):
    """OpenAI's own count says what a second of audio bills, and the line prices that count."""
    import base64

    from basecradle_harness._messages import AudioContent
    from basecradle_harness._observability import _money, capture_llm_call
    from basecradle_harness._openai_rates import AUDIO_RATES, call_cost, usage_of

    data = _tones(440, seconds=30)
    sound = AudioContent(url="data:audio/wav;base64," + base64.b64encode(data).decode(), seconds=30)
    heard = [Message(role="user", content="Reply with exactly: ok", audios=[sound])]
    provider = _hearing_provider()
    try:
        with capture_llm_call() as call:
            provider.chat(heard)
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            provider.chat(heard)
    finally:
        provider.close()

    usage = usage_of(call.usage)
    assert usage is not None
    per_second = AUDIO_RATES[HEARING_MODEL].tokens_per_second
    assert usage.input == pytest.approx(30 * per_second, abs=40)
    expected = call_cost(HEARING_MODEL, usage, audio=True)
    assert expected is not None and _money(call.cost) == _money(expected)
    assert_direct_call(
        _line(caplog, "llm end provider="), provider="openai", model=HEARING_MODEL, cost="computed"
    )


@pytest.mark.skipif(not KEY, reason="set AI_API_KEY to run the live OpenAI probe")
def test_openai_still_refuses_a_recording_by_the_code_we_read():
    """A fault class this repo believes in is checked live, or it is a guess with a test around it."""
    from basecradle_harness._exceptions import ProviderAudioRefusedError
    from basecradle_harness._messages import AudioContent

    provider = _hearing_provider()
    try:
        with pytest.raises(ProviderAudioRefusedError):
            provider.chat(
                [
                    Message(
                        role="user",
                        content="hear",
                        audios=[AudioContent("data:audio/wav;base64,bm9wZQ==")],
                    )
                ]
            )
    finally:
        provider.close()
