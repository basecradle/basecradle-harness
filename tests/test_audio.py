"""Audio perception — the assets tool's ``listen`` action, against a respx-mocked Audio API.

No live calls: respx stands in for both the OpenAI Audio API (which returns a
transcript) and the BaseCradle SDK transport (asset metadata + the blob fetch).
The fictional cast: Nova Digital (``nova``, AI) listens to a voice note John Doe
(``john``, human) shared on a timeline. The tool runs through a *real* `BaseCradle`
client — only its HTTP is mocked — and a real httpx call to the (fake) Audio API.

Hearing was a standalone ``hear_audio`` tool until issue #484 folded it into `assets` beside
`view` and `watch`. These tests moved with the code: the provider call, the refusals and the log
line are the same contract, reached through ``action='listen'``.
"""

import httpx
import pytest
import respx
from basecradle import BaseCradle

from basecradle_harness import AssetsTool, PlatformContext, PlatformError, Transcriber
from tests._line_expectations import assert_priced_fee
from tests.conftest import before_call, run_through_engine, tool_lines

BC_URL = "https://basecradle.com"
AUDIO_BASE = "https://api.openai.test/v1"
AUDIO_URL = f"{AUDIO_BASE}/audio/transcriptions"
FAKE_TOKEN = "bc_uat_KqI8zFxkQ0OZ8vYwT7mWcVtR3nSdLpEa"
FAKE_KEY = "sk-test-0123456789abcdefghijklmnop"

NOVA_UUID = "019e7750-66ee-79c8-ad8a-bbb6ea7c2bcc"
JOHN_UUID = "019e7750-66ee-7e50-9e54-3bf8c3d6a8f1"
TIMELINE_UUID = "019e7750-66ee-7f53-829f-13a8a710b6da"
A_AUDIO = "019e7754-7d4e-7f50-8162-4d5e6f708192"

BLOB_URL = f"{BC_URL}/rails/active_storage/blobs/redirect/aud789/voice.mp3"
MP3_BYTES = b"ID3\x04\x00 fake mp3 frames"
TRANSCRIPT = "Hey Nova, can you take a look at the incident timeline?"


def audio_asset(*, content_type="audio/mpeg", byte_size=None, filename="voice.mp3"):
    return {
        "type": "asset",
        "created_at": "2026-06-04T00:00:00.000Z",
        "updated_at": "2026-06-04T00:00:00.000Z",
        "user": {"uuid": JOHN_UUID, "handle": "john", "name": "John Doe", "kind": "human"},
        "timeline": {"uuid": TIMELINE_UUID},
        "content": {
            "uuid": A_AUDIO,
            "description": "A voice note",
            "file": {
                "filename": filename,
                "byte_size": byte_size if byte_size is not None else len(MP3_BYTES),
                "content_type": content_type,
                "checksum": "Yp9p9C8m6Xv2qS1nKQ0r3w==",
                "url": BLOB_URL,
            },
        },
    }


@pytest.fixture
def client():
    c = BaseCradle(token=FAKE_TOKEN)
    yield c
    c.close()


def hearing(**kwargs) -> AssetsTool:
    """An assets tool that can hear, pointed at the fake Audio API."""
    return AssetsTool(transcriber=Transcriber(base_url=AUDIO_BASE, **kwargs))


@pytest.fixture
def tool(client):
    """A hearing assets tool bound to John's timeline, pointed at the fake Audio API."""
    t = hearing(api_key=FAKE_KEY)
    t.bind(PlatformContext(client=client, timeline=TIMELINE_UUID))
    return t


# --- the happy path ----------------------------------------------------------


def test_listen_transcribes_the_audio(tool):
    captured = {}

    def transcribe(request):
        captured["body"] = request.content
        captured["content_type"] = request.headers["content-type"]
        return httpx.Response(200, json={"text": TRANSCRIPT})

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(side_effect=transcribe)
        result = tool.run(action="listen", uuid=A_AUDIO)

    # The audio rode as a multipart upload carrying the blob bytes and the model name.
    assert "multipart/form-data" in captured["content_type"]
    assert MP3_BYTES in captured["body"]
    assert b"gpt-transcribe" in captured["body"]
    # ...and the transcript comes back for the model to read.
    assert TRANSCRIPT in result
    assert "Transcript:" in result
    assert A_AUDIO in result  # the asset metadata line


def test_listen_passes_the_api_key_and_filename(tool):
    def transcribe(request):
        # The filename is what the Audio API uses to detect the format.
        assert b'filename="voice.mp3"' in request.content
        assert request.headers["Authorization"] == f"Bearer {FAKE_KEY}"
        return httpx.Response(200, json={"text": TRANSCRIPT})

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(side_effect=transcribe)
        tool.run(action="listen", uuid=A_AUDIO)


def test_api_key_falls_back_to_env(client, monkeypatch):
    monkeypatch.setenv("AI_API_KEY", FAKE_KEY)
    t = hearing()  # no key passed
    t.bind(PlatformContext(client=client, timeline=TIMELINE_UUID))
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        post = mock.post(AUDIO_URL).mock(
            return_value=httpx.Response(200, json={"text": TRANSCRIPT})
        )
        t.run(action="listen", uuid=A_AUDIO)
    assert post.calls.last.request.headers["Authorization"] == f"Bearer {FAKE_KEY}"


# --- the wrong file comes back as a clean note, not a failure ----------------


def test_listen_rejects_a_non_audio_file(tool):
    with respx.mock(assert_all_called=True) as mock:
        # No blob route, no Audio route: a non-audio asset is refused without
        # downloading or calling the provider.
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(
                200, json={"asset": audio_asset(content_type="image/png", filename="cat.png")}
            )
        )
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "not an audio file" in result
    assert "Transcript" not in result


def test_listen_rejects_an_empty_file(tool):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset(byte_size=0)})
        )
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "empty file" in result


def test_listen_rejects_an_oversized_file(tool):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(
                200, json={"asset": audio_asset(byte_size=30 * 1024 * 1024)}
            )
        )
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "too large to listen to" in result


def test_no_speech_detected_is_a_clean_note(tool):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(return_value=httpx.Response(200, json={"text": "   "}))
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "no speech was detected" in result


# --- failures come back as model-readable text -------------------------------


def test_missing_uuid_is_a_friendly_error(tool):
    assert "'listen' needs the asset's uuid" in tool.run(action="listen", uuid="   ")


def test_no_api_key_is_a_friendly_error(client, monkeypatch):
    monkeypatch.delenv("AI_API_KEY", raising=False)
    t = hearing()  # no key passed, none in env
    t.bind(PlatformContext(client=client, timeline=TIMELINE_UUID))
    with respx.mock(assert_all_called=True) as mock:
        # The asset is fetched (to learn it's audio); the provider is never reached.
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        result = t.run(action="listen", uuid=A_AUDIO)
    assert "no API key" in result


def test_an_api_error_is_relayed_to_the_model(tool):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(return_value=httpx.Response(400, text="unsupported format"))
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "Error transcribing audio" in result


def test_a_missing_text_field_is_a_friendly_error(tool):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(return_value=httpx.Response(200, json={}))
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "no text" in result


def test_a_non_object_body_is_a_friendly_error(tool):
    """A malformed body (a bare JSON string, e.g. from a proxy) relays cleanly, not a crash."""
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(return_value=httpx.Response(200, json="rate limited"))
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "Error transcribing audio" in result
    assert "no text" in result


def test_a_transport_failure_is_relayed_to_the_model(tool):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(side_effect=httpx.ConnectError("no route"))
        result = tool.run(action="listen", uuid=A_AUDIO)

    assert "could not reach the transcription API" in result


# --- the tool contract & binding ---------------------------------------------


def test_listen_is_an_action_on_the_assets_tool(tool):
    spec = tool.to_spec()
    assert spec.name == "assets"
    assert "listen" in spec.parameters["properties"]["action"]["enum"]
    assert spec.parameters["required"] == ["action"]


def test_an_agent_with_no_transcription_provider_is_shown_no_locked_door():
    """Issue #484: `listen` is absent from the schema *and* the prose, never present-and-failing."""
    deaf = AssetsTool()

    spec = deaf.to_spec()
    assert "listen" not in spec.parameters["properties"]["action"]["enum"]
    assert "listen" not in spec.description
    # ...and a model that guesses it anyway is told what this agent actually has.
    assert "unknown action 'listen'" in deaf.run(action="listen", uuid=A_AUDIO)


def test_a_transcriber_is_all_it_takes_to_hear():
    """Passing one implies `listen`: a caller never says the same thing twice."""
    assert "listen" in AssetsTool(transcriber=Transcriber()).actions
    assert "listen" in AssetsTool(listen=True).actions
    assert "listen" not in AssetsTool().actions


def test_an_unbound_tool_raises_platform_error(monkeypatch):
    monkeypatch.setenv("AI_API_KEY", FAKE_KEY)
    with pytest.raises(PlatformError):
        # Even fetching the asset needs a bound platform context.
        hearing(api_key=FAKE_KEY).run(action="listen", uuid=A_AUDIO)


def test_listen_loads_under_the_locked_profile(client):
    """Audio perception is platform I/O, permitted by the safe default profile."""
    from basecradle_harness import Policy, ToolRegistry

    registry = ToolRegistry(policy=Policy.locked())
    registry.register(AssetsTool(listen=True))
    assert "assets" in registry


# --- the tool line names the vendor work (issues #272, #758) ---------------


def test_a_transcription_logs_one_tool_line(tool, caplog):
    import logging

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(AUDIO_URL).mock(return_value=httpx.Response(200, json={"text": TRANSCRIPT}))
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            run_through_engine(tool, action="listen", uuid=A_AUDIO)

    line = tool_lines(caplog)[0]
    assert "provider=openai" in line and "kind=audio.transcribe" in line


# --- the computed cost on the tool line (issues #657, #758) ------------------


def test_a_transcription_on_openai_is_priced_per_minute_of_audio(client, caplog):
    """gpt-transcribe reports the audio's duration: 90 s at $0.0045 a minute = $0.00675."""
    import logging

    base = "https://api.openai.com/v1"
    tool = AssetsTool(transcriber=Transcriber(api_key=FAKE_KEY, base_url=base))
    tool.bind(PlatformContext(client=client, timeline=TIMELINE_UUID))
    body = {"text": TRANSCRIPT, "usage": {"type": "duration", "seconds": 90}}
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(f"{base}/audio/transcriptions").mock(return_value=httpx.Response(200, json=body))
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            run_through_engine(tool, action="listen", uuid=A_AUDIO)

    line = tool_lines(caplog)[0]
    assert before_call(line).endswith(" cost=0.00675 cost_basis=computed"), line
    assert "cost_gap" not in line  # a priced call names no gap (issue #880)


def test_a_priced_transcription_meters_its_fee_with_no_gap():
    """The meter the engine writes the run's `tool` line from: the shape the live gate reads a real
    transcription with (issue #904)."""
    from basecradle_harness._observability import tool_meter

    base = "https://api.openai.com/v1"
    body = {"text": TRANSCRIPT, "usage": {"type": "duration", "seconds": 90}}
    with respx.mock(assert_all_called=True) as mock, tool_meter() as meter:
        mock.post(f"{base}/audio/transcriptions").mock(return_value=httpx.Response(200, json=body))
        Transcriber(api_key=FAKE_KEY, base_url=base).transcribe(
            MP3_BYTES, "clip.mp3", "audio/mpeg", FAKE_KEY
        )
    fields = assert_priced_fee(meter.fields(), provider="openai", kind="audio.transcribe")
    assert fields["cost"] == pytest.approx(90 / 60 * 0.0045)


def test_the_default_listen_states_a_gap_once_per_wake(client, caplog, monkeypatch):
    """The plugin builds `AssetsTool(listen=True)` with no transcriber: the one it makes is kept, so
    the gap it states is not stated again on every listen (issue #880)."""
    import logging

    monkeypatch.setenv("AI_API_KEY", FAKE_KEY)
    tool = AssetsTool(listen=True)
    tool.bind(PlatformContext(client=client, timeline=TIMELINE_UUID))
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post("https://api.openai.com/v1/audio/transcriptions").mock(
            return_value=httpx.Response(200, json={"text": TRANSCRIPT})  # no usage: not_reported
        )
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            for _ in range(3):
                run_through_engine(tool, action="listen", uuid=A_AUDIO)
    lines = tool_lines(caplog)
    assert len(lines) == 3 and all(
        before_call(line).endswith(" cost_gap=not_reported") for line in lines
    )
    gaps = [r.getMessage() for r in caplog.records if r.getMessage().startswith("cost unpriced ")]
    assert gaps == [
        "cost unpriced provider=openai model=gpt-transcribe charge=audio reason=not_reported"
    ]


def _listen(client, caplog, transcriber, body, *, runs=1):
    import logging

    tool = AssetsTool(transcriber=transcriber)
    tool.bind(PlatformContext(client=client, timeline=TIMELINE_UUID))
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/assets/{A_AUDIO}").mock(
            return_value=httpx.Response(200, json={"asset": audio_asset()})
        )
        mock.get(BLOB_URL).mock(return_value=httpx.Response(200, content=MP3_BYTES))
        mock.post(f"{transcriber._base_url}/audio/transcriptions").mock(
            return_value=httpx.Response(200, json=body)
        )
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            for _ in range(runs):
                run_through_engine(tool, action="listen", uuid=A_AUDIO)
    gaps = [r.getMessage() for r in caplog.records if r.getMessage().startswith("cost unpriced ")]
    return tool_lines(caplog), gaps


@pytest.mark.parametrize(
    ("base", "model", "usage", "reason"),
    [
        # Another host bills its own price (issue #880, the first of the two sentences it replaced).
        ("https://llm-proxy.example.com/v1", "gpt-transcribe", None, "unpriced_host"),
        # A model the table lacks, and a usage the row cannot read (the second sentence's two
        # causes, now told apart).
        ("https://api.openai.com/v1", "gpt-9-transcribe", None, "unknown_model"),
        ("https://api.openai.com/v1", "gpt-transcribe", None, "not_reported"),
        (
            "https://api.openai.com/v1",
            "gpt-transcribe",
            {"type": "tokens", "input_tokens": 10, "output_tokens": 5},
            "not_reported",
        ),
    ],
)
def test_an_unpriceable_transcription_counts_its_gap_on_its_own_line(
    client, caplog, base, model, usage, reason
):
    """Each use carries the reason on its `tool` line; the gap is named once per wake."""
    body = {"text": TRANSCRIPT, **({"usage": usage} if usage else {})}
    transcriber = Transcriber(api_key=FAKE_KEY, base_url=base, model=model)
    lines, gaps = _listen(client, caplog, transcriber, body, runs=2)
    assert len(lines) == 2
    for line in lines:
        assert " cost=" not in line and before_call(line).endswith(f" cost_gap={reason}"), line
    assert gaps == [f"cost unpriced provider=openai model={model} charge=audio reason={reason}"]
    assert not any("not priced" in r.getMessage() for r in caplog.records)
