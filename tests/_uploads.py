"""The platform's one way to take a file, as respx routes (issue #1136).

An asset upload is three requests: ask the platform for an upload, send the bytes to the storage URL
it answers with, then create the asset by the upload's ``signed_id``. `mock_upload` stands in for all
three and records what each was sent, so a test reads the file's name, its bytes and the create's
headers back off the wire rather than off a call the tool says it made.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

BC_URL = "https://basecradle.com"
DIRECT_UPLOADS_URL = f"{BC_URL}/rails/active_storage/direct_uploads"
SIGNED_ID = "eyJfcmFpbHMiOnsiZGF0YSI6NDIsInB1ciI6ImJsb2JfaWQifX0=--3f9a"
#: The part of the storage URL that makes it a credential. No error or log line may carry it.
SIGNATURE = "5d41402abc4b2a76b9719d911017c592fakesignature"
STORAGE_URL = "https://storage.example.com/uploads/k3y"
SIGNED_URL = f"{STORAGE_URL}?X-Amz-Signature={SIGNATURE}"


@dataclass
class Sent:
    """One upload, as the platform and storage received it."""

    filename: str
    byte_size: int
    data: bytes = b""
    storage_headers: httpx.Headers = field(default_factory=httpx.Headers)
    description: str | None = None
    headers: httpx.Headers = field(default_factory=httpx.Headers)


def mock_upload(
    mock: Any,
    timeline: str,
    created: Callable[[Sent], dict[str, Any]],
    *,
    granted: httpx.Response | None = None,
    stored: httpx.Response | Exception | None = None,
) -> list[Sent]:
    """Mock the three steps, answering the create with ``created(sent)``. Returns the uploads so far.

    `granted` replaces the platform's answer to step 1 and `stored` replaces storage's to step 2, for
    a step that fails. A step after the failed one is still mocked, so a test can assert it was never
    reached: an upload that never reached storage has no ``data``, one never created no ``headers``.
    """
    uploads: list[Sent] = []

    def grant(request: httpx.Request) -> httpx.Response:
        blob = json.loads(request.content)["blob"]
        uploads.append(Sent(filename=blob["filename"], byte_size=blob["byte_size"]))
        if granted is not None:
            return granted
        headers = {"Content-Type": blob["content_type"], "Content-MD5": blob["checksum"]}
        return httpx.Response(
            200,
            json={
                "signed_id": SIGNED_ID,
                "direct_upload": {"url": SIGNED_URL, "headers": headers},
            },
        )

    def store(request: httpx.Request) -> httpx.Response:
        uploads[-1].data = request.read()
        uploads[-1].storage_headers = request.headers
        if isinstance(stored, Exception):
            raise stored
        return stored or httpx.Response(200)

    def create(request: httpx.Request) -> httpx.Response:
        asset = json.loads(request.content)["asset"]
        assert asset["file"] == SIGNED_ID  # the create names the upload, never carries the file
        uploads[-1].description = asset.get("description")
        uploads[-1].headers = request.headers
        return httpx.Response(201, json=created(uploads[-1]))

    mock.post(DIRECT_UPLOADS_URL).mock(side_effect=grant)
    mock.put(STORAGE_URL).mock(side_effect=store)
    mock.post(f"{BC_URL}/timelines/{timeline}/assets").mock(side_effect=create)
    return uploads
