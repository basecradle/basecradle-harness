"""Hearing: `listen` hands the sound to a brain that takes audio, and a file by path (issue #1122).

Every sound here is made by the test, so its length and format are known, and no test calls a model:
respx answers for OpenAI and for the platform. Whether the model truly hears is asked of the model,
in `tests/test_openai_live.py`.
"""

import array
import base64
import io
import json
import logging
import math
import os
import wave

import httpx
import pytest

from basecradle_harness import (
    ActivationContext,
    AssetsTool,
    Engine,
    Message,
    OpenAIProvider,
    PlatformContext,
    Tool,
    ToolCall,
    ToolRegistry,
    ToolResult,
    assets_options,
)
from basecradle_harness import _engine as engine_module
from basecradle_harness._assets import MAX_VIDEO_BYTES, open_home
from basecradle_harness._exceptions import ProviderAudioRefusedError, ProviderError
from basecradle_harness._hearing import AudioInput, audio_input, hearing, length, measure
from basecradle_harness._messages import AudioContent
from basecradle_harness._openai import audio_input_for
from basecradle_harness._openai_rates import Usage, call_cost
from basecradle_harness._policy import SHELL

from .conftest import FAKE_KEY, out_function_call, out_message, plain, responses_body

MODEL = "gpt-6.3-astra"
TIMELINE = "019e7754-2f87-7b0c-a6a5-c69bb4f4f5c8"
DEAF_MODEL = "gpt-6.2-sol"
OPENAI = "https://api.openai.com/v1"
LIMITS = audio_input_for("openai", "responses", MODEL)


def tone(seconds=1.0, hertz=440, rate=8_000):
    """A WAV of one steady tone."""
    samples = array.array(
        "h",
        (int(9000 * math.sin(2 * math.pi * hertz * i / rate)) for i in range(int(seconds * rate))),
    )
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())
    return buffer.getvalue()


def encoded(container, codec, rate=48_000):
    """One second of sound in another container."""
    import av

    buffer = io.BytesIO()
    with av.open(buffer, "w", format=container) as out:
        stream = out.add_stream(codec, rate=rate, layout="mono")
        frame = av.AudioFrame(format="s16", layout="mono", samples=rate)
        pcm = array.array("h", (int(9000 * math.sin(i / 20)) for i in range(rate))).tobytes()
        frame.planes[0].update(pcm + bytes(frame.planes[0].buffer_size - len(pcm)))
        frame.sample_rate, frame.pts = rate, 0
        for packet in [*stream.encode(frame), *stream.encode(None)]:
            out.mux(packet)
    return buffer.getvalue()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def hearing_tool(**options):
    return AssetsTool(hears=LIMITS, home=True, **options)


# --- which models hear, declared once ---------------------------------------------------------


def test_only_the_declared_model_on_the_declared_surface_hears():
    assert isinstance(LIMITS, AudioInput)
    assert audio_input_for("openai", "chat", MODEL) is None
    assert audio_input_for("openrouter", "responses", MODEL) is None
    assert audio_input_for("openai", "responses", DEAF_MODEL) is None
    # Never guessed from a name that looks like it.
    assert audio_input_for("openai", "responses", f"{MODEL}-mini") is None


def context(model=MODEL, *, provider="openai", sdk="openai", surface="responses"):
    return ActivationContext(
        provider=provider, sdk=sdk, surface=surface, model=model, env={"AI_API_KEY": FAKE_KEY}
    )


@pytest.mark.parametrize("model", [MODEL, DEAF_MODEL])
@pytest.mark.parametrize("surface", ["responses", "chat"])
def test_the_tool_and_the_adapter_read_one_declaration(model, surface):
    adapter = OpenAIProvider(model=model, api_key=FAKE_KEY, surface=surface)
    assert assets_options(context(model, surface=surface)).get("hears") == hearing(adapter)
    adapter.close()


@pytest.mark.parametrize("answer", [None, True, {"max_seconds": 5}])
def test_a_provider_that_does_not_declare_audio_is_never_sent_any(answer):
    class Odd:
        def audio_input(self):
            return answer

    assert hearing(Odd()) is None
    assert hearing(object()) is None


# --- the tool's words --------------------------------------------------------------------------


def test_a_hearing_brain_is_told_it_hears_the_sound_and_any_other_that_it_reads_a_transcript():
    hears = AssetsTool(**assets_options(context())).description
    assert "so you hear the sound itself" in hears and "timbre" in hears
    assert "transcribed" not in hears
    reads = AssetsTool(**assets_options(context(DEAF_MODEL)))
    assert "hear the sound itself" not in reads.description
    # A brain that takes no audio has exactly the tool it had before.
    assert reads.description == AssetsTool(listen=True).description
    assert reads.parameters == AssetsTool(listen=True).parameters


# --- a file in the agent's own home ------------------------------------------------------------


class ShellLike(Tool):
    name = "shell"
    description = "Runs a command."
    parameters = {"type": "object", "properties": {}}
    requires = frozenset({SHELL})

    def run(self):
        return ""


def test_path_is_offered_beside_a_shell_and_nowhere_else():
    alone, beside = AssetsTool(), AssetsTool()
    open_home([alone])
    open_home([beside, ShellLike()])

    assert "path" not in alone.parameters["properties"] and "'path'" not in alone.description
    assert "path" in beside.parameters["properties"] and "'path'" in beside.description


def test_an_agent_without_a_shell_cannot_use_path_by_naming_it(home):
    (home / "memory.db").write_bytes(b"what the agent knows")
    for action in ("view", "watch", "create"):
        said = AssetsTool().run(action=action, path="memory.db")
        assert said == f"Error: {action!r} does not take a 'path' here."


def test_listen_by_path_returns_the_sound_and_says_what_it_is(home):
    (home / "take.wav").write_bytes(tone(2))

    result = hearing_tool().run(action="listen", path="take.wav")

    assert isinstance(result, ToolResult)
    assert result.text.endswith("(audio — 2.0s, 8000 Hz, mono)")
    (sound,) = result.audios
    assert sound.alt == "take.wav" and sound.seconds == pytest.approx(2)
    assert base64.b64decode(sound.url.removeprefix("data:audio/wav;base64,")) == tone(2)


@pytest.mark.parametrize("spelled", ["~/a/take.wav", "a/take.wav", "{home}/a/take.wav"])
def test_a_path_means_what_it_means_in_the_shell(home, spelled):
    (home / "a").mkdir()
    (home / "a" / "take.wav").write_bytes(tone())
    result = hearing_tool().run(action="listen", path=spelled.format(home=home))
    assert result.audios


def test_view_and_watch_open_a_path_through_the_same_seam(home):
    from tests.test_video import make_video

    (home / "plot.png").write_bytes(b"\x89PNG\r\n\x1a\n pixels")
    (home / "clip.mp4").write_bytes(make_video(seconds=1))
    tool = AssetsTool(home=True)

    assert tool.run(action="view", path="plot.png").images[0].alt == "plot.png"
    assert tool.run(action="watch", path="clip.mp4").videos[0].alt == "clip.mp4"


def test_a_path_that_cannot_be_read_fails_as_a_read_does(home):
    tool = hearing_tool()
    assert "No such file" in tool.run(action="listen", path="gone.wav")
    assert "not a regular file" in tool.run(action="listen", path="~")
    os.mkfifo(home / "pipe.wav")  # opening one would wait forever
    assert "not a regular file" in tool.run(action="listen", path="pipe.wav")
    assert "cannot open" in tool.run(action="listen", path="a\0b.wav")
    if os.geteuid():
        (home / "theirs.wav").write_bytes(tone())
        (home / "theirs.wav").chmod(0)
        assert "Permission denied" in tool.run(action="listen", path="theirs.wav")


def test_a_file_too_large_for_this_machine_is_refused_unread(home):
    with open(home / "huge.wav", "wb") as handle:
        handle.truncate(MAX_VIDEO_BYTES + 1)  # sparse: the size without the bytes
    assert "will load" in hearing_tool().run(action="listen", path="huge.wav")


def test_a_blank_argument_is_no_argument(home):
    (home / "take.wav").write_bytes(tone())
    blanks = {"uuid": " ", "content": " ", "filename": " ", "every": 1, "start": 0, "end": 7}
    assert hearing_tool().run(action="listen", path="take.wav", **blanks).audios
    # And a blank path beside a uuid, or beside an action that takes none, changes nothing.
    assert hearing_tool().run(action="view", path="") == AssetsTool().run(action="view")


def test_a_path_beside_what_it_replaces_is_refused(home):
    (home / "take.wav").write_bytes(tone())
    tool = hearing_tool()
    assert "not both" in tool.run(action="listen", path="take.wav", uuid="019e7754")
    assert "does not take a 'path'" in tool.run(action="read", path="take.wav")


@pytest.mark.parametrize("home_offered", [True, False])
def test_a_create_made_again_never_says_a_vanished_file_was_not_uploaded(home, home_offered):
    """The wake that first made the call may have uploaded it before it died."""
    registry = ToolRegistry()
    tool = AssetsTool(home=home_offered)
    tool.bind(PlatformContext(client=None, timeline=TIMELINE))
    registry.register(tool)
    engine = Engine(Scripted(), registry)
    asked = {"action": "create", "path": "gone.wav"}

    again = engine.run_tool("assets", asked)  # only the recovery calls this
    assert "may already be on the timeline" in again and "'list'" in again
    assert "already" not in tool.run(**asked)  # a first call is told plainly


# --- limits, said ------------------------------------------------------------------------------


class File:
    def __init__(self, data, content_type="audio/wav", filename="take.wav"):
        self.byte_size, self.content_type, self.filename = len(data), content_type, filename
        self.data = data


@pytest.fixture
def opened(monkeypatch):
    """`audio_input` over bytes in hand, whatever fetches them in a wake."""
    monkeypatch.setattr("basecradle_harness._hearing._fetch", lambda file: file.data)
    return lambda file, limits=LIMITS: audio_input(file, limits)


def narrow(**limits):
    return AudioInput(**{**vars(LIMITS), **limits})


def mp3(seconds, **options):
    """An MP3 of noise after a silent start, whose first frames say little about its bitrate."""
    import av

    buffer = io.BytesIO()
    with av.open(buffer, "w", format="mp3", options=options) as out:
        stream = out.add_stream("libmp3lame", rate=8_000, layout="mono")
        stream.codec_context.qscale = True
        stream.codec_context.global_quality = 0
        for block in range(int(seconds * 10)):
            frame = av.AudioFrame(format="s16", layout="mono", samples=800)
            size = frame.planes[0].buffer_size
            frame.planes[0].update(bytes(size) if block < 20 else os.urandom(size))
            frame.sample_rate, frame.pts = 8_000, block * 800
            out.mux(stream.encode(frame))
        out.mux(stream.encode(None))
    return buffer.getvalue()


def test_a_length_is_counted_and_never_taken_from_a_guess():
    """An MP3 written to a pipe states no length, and FFmpeg's guess runs far over the truth."""
    import av

    data = mp3(20, write_xing="0")
    with av.open(io.BytesIO(data)) as container:
        guess = container.duration / av.time_base
    assert guess > 25  # or this proves nothing
    assert measure(data, ceiling=25).seconds == pytest.approx(20, abs=0.5)


def test_a_damaged_stretch_does_not_end_the_count():
    data = mp3(20)
    middle = len(data) // 2
    damaged = data[:middle] + b"\x00\xff" * 200 + data[middle + 400 :]
    assert measure(damaged, ceiling=60).seconds == pytest.approx(20, abs=1)


def test_a_recording_too_long_is_described_with_the_limit_its_size_and_its_length(opened):
    said = opened(File(tone(5)), narrow(max_seconds=3))
    assert f"{len(tone(5))} bytes, 5.0s long" in said
    assert "at most 3.0s" in said and "Cut it" in said


def test_a_recording_too_large_is_described_the_same_way(opened):
    limits = narrow(max_url_chars=20_000)
    said = opened(File(tone(5)), limits)
    assert f"{len(tone(5))} bytes, 5.0s long" in said and f"{limits.max_bytes} bytes a file" in said


def test_the_largest_file_allowed_makes_a_data_url_inside_the_vendors_limit():
    prefix = len("data:audio/mpeg;base64,")
    assert prefix + 4 * math.ceil(LIMITS.max_bytes / 3) <= LIMITS.max_url_chars == 50 * 1024 * 1024


@pytest.mark.parametrize(
    ("container", "codec", "sent_as"),
    [
        ("mp3", "libmp3lame", "audio/mpeg"),
        ("ipod", "aac", "audio/mp4"),
        ("webm", "libopus", "audio/webm"),
        ("ogg", "libopus", "audio/ogg"),
    ],
)
def test_the_type_sent_is_read_off_the_bytes_and_never_off_the_label(
    opened, container, codec, sent_as
):
    # OpenAI refuses a file whose stated type is not what its bytes are.
    result = opened(File(encoded(container, codec), content_type="application/octet-stream"))
    assert result.url.startswith(f"data:{sent_as};base64,")


def test_a_format_the_model_does_not_take_is_named_with_the_ones_it_does(opened):
    said = opened(File(encoded("flac", "flac"), content_type="audio/flac", filename="a.flac"))
    assert "(flac)" in said and "WAV, MP3, M4A, WebM and Ogg" in said


def test_what_is_not_a_recording_is_said_and_never_sent(opened):
    from tests.test_video import make_video

    assert "could not be played" in opened(File(b"not a sound" * 50))
    assert "Use 'watch' for video" in opened(File(make_video(1), content_type="video/mp4"))
    assert "for images" in opened(File(b"\x89PNG", content_type="image/png"))
    assert "nothing to hear" in opened(File(b""))


def test_a_wav_whose_header_lies_is_measured_by_its_sound():
    """A WAV written to a pipe states no length, which is how a shell often makes one."""
    data = bytearray(tone(2))
    data[4:8] = data[40:44] = b"\xff\xff\xff\xff"
    assert measure(bytes(data), ceiling=60).seconds == pytest.approx(2)


def test_lengths_read_as_a_person_says_them():
    assert [length(4.21), length(59.96), length(185), length(1200)] == [
        "4.2s",
        "60.0s",
        "3m 05s",
        "20m 00s",
    ]


# --- the engine: playing it --------------------------------------------------------------------


class Player(Tool):
    """Plays the next of its recordings on each call."""

    name = "play"
    description = "Plays a recording."
    parameters = {"type": "object", "properties": {}}

    def __init__(self, *sounds):
        self.sounds = list(sounds)

    def run(self):
        return ToolResult(text="here it is", audios=[self.sounds.pop(0)])


def sound(name, seconds=1.0, url="data:audio/wav;base64,AAAA"):
    return AudioContent(url=url, alt=name, seconds=seconds)


class Scripted:
    model = MODEL

    def __init__(self, *turns, hears=LIMITS):
        self.turns, self.hears, self.heard, self.said = list(turns), hears, [], []

    def audio_input(self):
        return self.hears

    def chat(self, messages, tools=None):
        self.heard.append([clip.alt for m in messages for clip in m.audios])
        self.said.append([m.content for m in messages])
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn


def calls(count=1):
    return [
        Message.assistant(tool_calls=[ToolCall(id=f"call_{i}", name="play", arguments={})])
        for i in range(count)
    ]


def together(count):
    """One reply that plays several recordings at once."""
    return Message.assistant(
        tool_calls=[ToolCall(id=f"both_{i}", name="play", arguments={}) for i in range(count)]
    )


def run(provider, *sounds, history=None, max_steps=24):
    registry = ToolRegistry()
    registry.register(Player(*sounds))
    history = [Message.user("How does it sound?")] if history is None else history
    reply = Engine(provider, registry, max_steps=max_steps).run(history)
    return reply, history


def test_the_recording_reaches_the_next_call_and_is_gone_when_the_turn_ends():
    provider = Scripted(*calls(), Message.assistant(content="Bright."))

    _, history = run(provider, sound("take.wav"))

    assert provider.heard == [[], ["take.wav"]]
    (turn,) = [m for m in history if m.injected and m.role == "user"]
    assert turn.content == "(Playing audio: take.wav)" and turn.audios == []


def test_no_recording_is_ever_written_to_a_transcript():
    played = Message(role="user", content="(Playing audio: a.wav)", audios=[sound("a.wav")])
    assert "AAAA" not in json.dumps(played.to_dict())


def test_the_newest_recordings_stay_and_the_oldest_leaves_saying_so():
    """Render, listen, revise: one turn plays more than the vendor takes in one request."""
    provider = Scripted(*calls(3), Message.assistant(content="Take three."))

    run(
        provider,
        *(sound(f"take{n}.wav", seconds=500) for n in (1, 2, 3)),
    )

    assert provider.heard[-1] == ["take2.wav", "take3.wav"]  # 1,398 s fit and 1,500 do not
    assert any("take1.wav was played to you here" in (said or "") for said in provider.said[-1])


def test_a_recording_no_request_carried_is_never_said_to_have_been_played(caplog):
    """Three opened in one step hold more than a request: the first was never in any of them."""
    provider = Scripted(together(3), Message.assistant(content="ok"))
    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        run(provider, *(sound(f"mix{n}.wav", seconds=600) for n in (1, 2, 3)))

    assert provider.heard[-1] == ["mix2.wav", "mix3.wav"]
    (said,) = [m for m in provider.said[-1] if m and "mix1.wav" in m]
    assert "mix1.wav was not played" in said and "on its own" in said
    assert "reason=over_request_limit" in plain(caplog.text)


def test_a_refusal_of_several_recordings_blames_none_of_them(caplog):
    """The vendor does not say which, so the agent is told that, and what to do about it."""
    provider = Scripted(
        *calls(),
        together(3),
        ProviderAudioRefusedError("We couldn't read the audio input.", status_code=400),
        Message.assistant(content="One of them is broken."),
    )
    names = ["earlier.wav", "bad.wav", "good1.wav", "good2.wav"]
    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        run(provider, *map(sound, names))

    # What an answered request already carried is no suspect and stays; the new ones leave together.
    assert provider.heard[-2:] == [names, ["earlier.wav"]]
    for name in names[1:]:
        (said,) = [m for m in provider.said[-1] if m and name in m]
        assert "refused 3 recordings sent together" in said and "did not say which" in said
    assert plain(caplog.text).count("reason=refused") == 3


def test_what_is_held_is_bounded_for_this_machine_too(monkeypatch):
    monkeypatch.setattr(engine_module, "HELD_AUDIO_CHARS", 50)
    provider = Scripted(*calls(2), Message.assistant(content="ok"))
    run(provider, sound("one.wav"), sound("two.wav"))
    assert provider.heard[-1] == ["two.wav"]


def test_a_recording_the_vendor_refuses_costs_that_recording_and_not_the_wake(caplog):
    provider = Scripted(
        *calls(),
        ProviderAudioRefusedError("We couldn't read the audio input.", status_code=400),
        Message.assistant(content="It would not play."),
    )

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        reply, _ = run(provider, sound("bad.wav"))

    assert reply.content == "It would not play."
    assert provider.heard == [[], ["bad.wav"], []]
    assert any("bad.wav was not played" in (s or "") for s in provider.said[-1])
    (line,) = [plain(r.getMessage()) for r in caplog.records if "withheld" in r.getMessage()]
    assert line == (
        "listen audio withheld from the model audio=bad.wav model=gpt-6.3-astra reason=refused "
        'detail="We couldn\'t read the audio input."'
    )


def test_a_refusal_with_no_recording_left_to_take_out_is_the_callers():
    with pytest.raises(ProviderAudioRefusedError):
        run(Scripted(ProviderAudioRefusedError("no", status_code=400)))


def test_a_refusal_on_the_reserved_last_call_is_survived_too():
    provider = Scripted(
        *calls(),
        ProviderAudioRefusedError("no", status_code=400),
        Message.assistant(content="Out of steps."),
    )
    run(provider, sound("bad.wav"), max_steps=1)
    assert provider.heard[-1] == []


def test_a_model_that_takes_no_audio_is_never_sent_any(caplog):
    provider = Scripted(*calls(), Message.assistant(content="ok"), hears=None)
    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        run(provider, sound("take.wav"))
    assert provider.heard == [[], []]
    assert any("No audio input on this model" in (s or "") for s in provider.said[-1])
    assert "reason=no_audio_input" in caplog.text


# --- the wire ----------------------------------------------------------------------------------


def body(*output, usage=None):
    stated = {"usage": usage} if usage else {}
    return {**responses_body(*output), "model": MODEL, **stated}


def adapter(model=MODEL, **options):
    return OpenAIProvider(model=model, api_key=FAKE_KEY, base_url=OPENAI, max_retries=0, **options)


def test_the_sound_leaves_as_the_vendors_own_audio_part(router, home):
    """A whole turn by path: the model asks, the file is read, the next request carries its bytes."""
    (home / "take.wav").write_bytes(tone())
    route = router.post(f"{OPENAI}/responses").mock(
        side_effect=[
            httpx.Response(200, json=r)
            for r in (
                body(
                    out_function_call(
                        call_id="call_1",
                        name="assets",
                        arguments={"action": "listen", "path": "take.wav"},
                    )
                ),
                body(out_message("One steady tone.")),
            )
        ]
    )
    registry = ToolRegistry()
    registry.register(hearing_tool())

    reply = Engine(adapter(), registry).run([Message.user("Listen to take.wav.")])

    assert reply.content == "One steady tone."
    sent = json.loads(route.calls[1].request.content)["input"]
    (part,) = [
        part
        for item in sent
        if isinstance(item.get("content"), list)
        for part in item["content"]
        if part["type"] == "input_audio"
    ]
    assert part == {
        "type": "input_audio",
        "audio_url": "data:audio/wav;base64," + base64.b64encode(tone()).decode(),
    }


@pytest.mark.parametrize("code", ["audio_too_large", "invalid_audio_data"])
def test_openais_refusal_of_a_recording_is_read_by_its_code(router, code):
    # "too long" is also how a context overflow reads, and compacting would not shorten a recording.
    refused = {
        "error": {
            "code": code,
            "message": "The audio input is too long.",
            "param": "input",
            "type": "invalid_request_error",
        }
    }
    router.post(f"{OPENAI}/responses").mock(return_value=httpx.Response(400, json=refused))
    with pytest.raises(ProviderAudioRefusedError, match="too long"):
        adapter().chat([Message(role="user", content="hear", audios=[sound("a.wav")])])


def test_a_surface_not_taught_audio_fails_loudly_rather_than_dropping_it():
    """The other adapters pin the same in their own files."""
    from basecradle_harness._openai_wire import chat_message_to_wire

    with pytest.raises(ProviderError, match="audio reached Chat Completions"):
        chat_message_to_wire(Message(role="user", content="hear", audios=[sound("a.wav")]))


# --- the price ---------------------------------------------------------------------------------


def test_an_audio_call_is_priced_at_the_published_audio_rate(router, caplog):
    usage = {"input_tokens": 1_231, "output_tokens": 10, "total_tokens": 1_241}
    router.post(f"{OPENAI}/responses").mock(
        return_value=httpx.Response(200, json=body(out_message("ok"), usage=usage))
    )
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        adapter().chat([Message(role="user", content="hear", audios=[sound("a.wav", 60)])])
    line = next(m for r in caplog.records if (m := plain(r.getMessage())).startswith("llm end"))
    cost = float(line.split(" cost=")[1].split()[0])
    output = call_cost(MODEL, Usage(input=0, cached=0, cache_write=0, output=10))
    assert cost == pytest.approx(1_231 * 8.00 / 1_000_000 + output)


def test_a_call_whose_audio_costs_something_else_is_unpriced_and_never_estimated(monkeypatch):
    from basecradle_harness import _openai_rates as rates

    usage = Usage(input=1_000, cached=0, cache_write=0, output=10)
    assert call_cost(MODEL, usage, audio=True) == call_cost(MODEL, usage)

    monkeypatch.setitem(rates.AUDIO_RATES, MODEL, rates.AudioRates(32.0, 0.4, 20))
    assert call_cost(MODEL, usage, audio=True) is None
    assert call_cost(MODEL, usage) is not None  # a call with no audio is priced as ever
    monkeypatch.delitem(rates.AUDIO_RATES, MODEL)
    assert call_cost(MODEL, usage, audio=True) is None


def test_audio_past_the_short_context_rate_is_unpriced():
    long = Usage(input=2_000_000, cached=0, cache_write=0, output=10)
    assert call_cost(MODEL, long, audio=True) is None
