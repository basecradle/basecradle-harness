"""A file that could not be uploaded is a tool failure the agent can read (issue #1136).

Every uploader goes through `_assets._upload`. Each caller of it in a tool is run here (an edit and
a video share their generator's), through the engine's own dispatch, against a storage that refuses
the bytes, a storage that cannot be reached, and a platform that refuses the file. The agent reads
one plain sentence with the reason. The storage URL is a credential, so it is in neither the result
nor the log.
"""

from __future__ import annotations

import base64
import logging

import httpx
import pytest
import respx
from basecradle import BaseCradle

from basecradle_harness import AssetsTool, GenerateImageTool, PlatformContext
from basecradle_harness._grok import GrokGenerateImageTool
from basecradle_harness._mcp import McpImageStore
from basecradle_harness._unspoken import SpeechLedger
from tests._uploads import BC_URL, SIGNATURE, STORAGE_URL, mock_upload
from tests.conftest import run_through_engine, tool_lines
from tests.test_images import FAKE_KEY, FAKE_TOKEN, PNG_BYTES, TIMELINE_UUID, _timeline_envelope

MEDIA_BASE = "https://media.test/v1"

#: Every tool code path that uploads a file: the tool, and the call that reaches it.
UPLOADERS = {
    "create": (AssetsTool, {"action": "create", "content": "hello", "filename": "notes.md"}),
    "create by path": (lambda: AssetsTool(home=True), {"action": "create", "path": "plot.png"}),
    "post_image": (AssetsTool, {"action": "post_image"}),
    "generate_image": (
        lambda: GenerateImageTool(api_key=FAKE_KEY, base_url=MEDIA_BASE),
        {"prompt": "a red cube"},
    ),
    "grok_generate_image": (
        lambda: GrokGenerateImageTool(api_key=FAKE_KEY, base_url=MEDIA_BASE),
        {"prompt": "a red cube"},
    ),
}

TOO_LARGE = {
    "type": "https://basecradle.com/docs/api#error-validation_failed",
    "title": "Validation Failed",
    "status": 422,
    "code": "validation_failed",
    "detail": "File is too large (max 1 GB)",
    "errors": {"file": ["is too large (max 1 GB)"]},
}

#: What goes wrong, what the agent must be told of it, and whether the bytes were sent by then.
FAILURES = {
    "storage refuses": (
        {"stored": httpx.Response(403, text=f"SignatureDoesNotMatch {SIGNATURE}")},
        "storage answered HTTP 403. The asset was not created.",
        True,
    ),
    "storage is unreachable": (
        {"stored": httpx.ConnectError(f"no route to {STORAGE_URL}?sig={SIGNATURE}")},
        "it stopped before storage answered (ConnectError). The asset was not created.",
        True,
    ),
    "the platform refuses the file": (
        {"granted": httpx.Response(422, json=TOO_LARGE)},
        "File is too large (max 1 GB)",
        False,
    ),
}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("uploader", UPLOADERS)
def test_a_failed_upload_is_a_sentence_the_agent_can_read(
    uploader, failure, tmp_path, monkeypatch, caplog
):
    make, arguments = UPLOADERS[uploader]
    steps, reason, sent_to_storage = FAILURES[failure]
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "plot.png").write_bytes(PNG_BYTES)
    captures = McpImageStore()
    captures.stash("image/png", PNG_BYTES)
    speech = SpeechLedger()

    tool = make()
    with BaseCradle(token=FAKE_TOKEN) as client, respx.mock(assert_all_called=False) as mock:
        tool.bind(
            PlatformContext(
                client=client, timeline=TIMELINE_UUID, mcp_images=captures, speech=speech
            )
        )
        mock.get(f"{BC_URL}/timelines/{TIMELINE_UUID}").respond(json=_timeline_envelope())
        mock.post(f"{MEDIA_BASE}/images/generations").respond(
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode()}]}
        )
        uploads = mock_upload(mock, TIMELINE_UUID, lambda sent: {}, **steps)
        with caplog.at_level(logging.INFO):
            result = run_through_engine(tool, **arguments)

    assert result.startswith(f"Error running {tool.name!r}: ")
    assert reason in result
    assert "Traceback" not in result and "\n" not in result

    (sent,) = uploads  # tried once: one upload asked for, and no asset created from it
    assert bool(sent.data) is sent_to_storage
    assert not sent.headers
    assert not speech.acts  # so the wake never counts it as something the agent did

    (line,) = tool_lines(caplog)
    assert "outcome=error" in line and reason in line
    for told in (result, caplog.text):
        assert SIGNATURE not in told and STORAGE_URL not in told
