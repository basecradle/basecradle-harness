"""Let the agent hear: what a model takes as audio, and one file as that input.

On a brain that accepts audio, the assets tool's `listen` hands the model the **sound itself**, so an
agent can judge pitch, timbre, rhythm and mix, not only words (issue #1122). Everywhere else `listen`
stays what it was, a transcript (`_audio.Transcriber`).

The shape is `view`'s: the tool returns the audio (`AudioContent` on a `ToolResult`), the engine
carries it on an injected user turn and evicts it when the turn ends (`_engine._show_audio`), and
the adapter writes it as the vendor's own content part.

**Which models hear is declared, never guessed from a name.** An adapter answers `audio_input()` with
an `AudioInput`, the vendor's published terms, for exactly the models the vendor says take audio. The
tool asks the same declaration through `declared`, because its words are written before any adapter
exists. The read is **fail-closed** like `_assets.model_sees_video`: there is a fallback (the
transcript), and an audio part sent to a model that takes none is a 400 that fails the wake.

**The limits here are a deliberate exception to "no vendor cap table"**, ordered by issue #1122: a
file over a limit is described with the limit, its size and its length, so the agent can cut it. They
live with the adapter's declaration and nowhere else, and the vendor's own refusal is still handled
(`ProviderAudioRefusedError`), so a limit that moves costs a file, never a wake.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from basecradle_harness._assets import (
    MAX_VIDEO_BYTES,
    _data_url,
    _fetch,
    _is_image,
    _is_text,
)
from basecradle_harness._messages import AudioContent

if TYPE_CHECKING:
    from basecradle_harness._plugins import ActivationContext

_log = logging.getLogger("basecradle_harness")


@dataclass(frozen=True)
class AudioInput:
    """What one model takes as audio, in its vendor's published terms.

    `containers` maps FFmpeg's name for a container to the media type the vendor wants for it, so the
    type on the wire is read off the bytes and never off a file name.
    """

    containers: Mapping[str, str]
    formats: str
    max_seconds: float
    #: The longest data URL one file may be, prefix and base64 included.
    max_url_chars: int
    #: The most audio one request may carry, over every recording in it.
    max_request_seconds: float

    @property
    def max_bytes(self) -> int:
        """The largest file whose data URL fits `max_url_chars` (64 is room for the prefix)."""
        return (self.max_url_chars - 64) // 4 * 3


def hearing(provider: object) -> AudioInput | None:
    """What the configured model takes as audio, or ``None`` for a model that takes none."""
    capability = getattr(provider, "audio_input", None)
    if not callable(capability):
        return None
    try:
        answer = capability()
    except Exception as exc:  # noqa: BLE001 - a capability read must never break a wake
        _log.warning("Could not read the model's audio capability from the provider: %s", exc)
        return None
    return answer if isinstance(answer, AudioInput) else None


def declared(ctx: ActivationContext) -> AudioInput | None:
    """The same answer for a config whose adapter is not built yet. An adapter taught audio joins here."""
    if ctx.sdk == "openai":
        from basecradle_harness._openai import audio_input_for

        return audio_input_for(ctx.provider, ctx.surface, ctx.model)
    return None


@dataclass(frozen=True)
class Sound:
    """What was measured off an audio file's own bytes."""

    seconds: float
    container: str
    rate: int
    channels: int


def measure(data: bytes, *, ceiling: float) -> Sound:
    """Read a file's length, container, sample rate and channels, or raise `ValueError`.

    The sound is decoded and counted, whatever the header says: a header can be missing (a WAV or an
    MP3 streamed to disk states none, and FFmpeg's guess at an MP3's can be five times too long), and a
    file that does not decode should be refused here, in words, rather than by the vendor. A damaged
    stretch is stepped over, since the sound after it still plays. Counting stops past `ceiling`, so a
    long file costs no more than a file at the limit.
    """
    import av

    try:
        container = av.open(io.BytesIO(data))
    except Exception as exc:  # every demuxer failure is one thing: not a readable file
        raise ValueError(f"not readable as audio: {exc}") from exc
    with container:
        attached = av.stream.Disposition.attached_pic
        if any(not (s.disposition & attached) for s in container.streams.video):
            raise ValueError("it is a video. Use 'watch' for video")
        if not container.streams.audio:
            raise ValueError("it has no audio track")
        stream = container.streams.audio[0]
        stated = float(container.duration) / av.time_base if container.duration else 0.0
        counted = 0.0
        fault: Exception | None = None
        try:
            for packet in container.demux(stream):
                try:
                    frames = packet.decode()
                except Exception as exc:  # noqa: BLE001 - a damaged packet is stepped over
                    fault = exc
                    continue
                counted += sum(frame.samples / frame.sample_rate for frame in frames)
                if counted > ceiling:
                    break
        except Exception as exc:  # noqa: BLE001 - the container broke off; what came before counts
            fault = exc
        if not counted:
            raise ValueError(
                f"it would not decode: {fault}" if fault else "there is no sound in it"
            )
        return Sound(
            # A count that stopped at the ceiling is a floor; the header may know the whole length.
            seconds=max(counted, stated) if counted > ceiling else counted,
            container=container.format.name,
            rate=int(stream.codec_context.sample_rate or 0),
            channels=int(stream.codec_context.channels or 0),
        )


def length(seconds: float) -> str:
    """A length as a person reads one: ``4.2s`` under a minute, ``3m 05s`` over it."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m {rest:02d}s"


def audio_input(file: Any, limits: AudioInput) -> AudioContent | str:
    """A file as audio this model can hear, or a short reason it cannot be played.

    `image_input`'s audio sibling. The bytes go exactly as they are: nothing is cut, converted or
    re-encoded to fit a limit. A file over one is described with the limit and its own size and
    length, and cutting it is the agent's to do.
    """
    kind = file.content_type
    # A `video/webm` or `video/mp4` may hold sound alone, so a video type is left to `measure`.
    if _is_image(kind) or _is_text(kind):
        return (
            "not an audio file — 'listen' is for audio. Use 'read' for text, 'view' for images, "
            "'watch' for video."
        )
    if file.byte_size <= 0:
        return "empty file — nothing to hear."
    most = (
        f"this model hears at most {length(limits.max_seconds)} and {limits.max_bytes} bytes a "
        "file. Cut it a little under that or encode it smaller (MP3, for example), then listen again."
    )
    if file.byte_size > MAX_VIDEO_BYTES:  # what this machine will hold, as for a clip
        return f"{file.byte_size} bytes, too large to load, so its length was not read — {most}"
    data = _fetch(file)
    try:
        sound = measure(data, ceiling=limits.max_seconds)
    except ValueError as exc:
        return f"could not be played: {exc}."
    if len(data) > limits.max_bytes or sound.seconds > limits.max_seconds:
        return f"{len(data)} bytes, {length(sound.seconds)} long — {most}"
    media_type = limits.containers.get(sound.container)
    if media_type is None:
        return (
            f"{len(data)} bytes, {length(sound.seconds)} long, in a format this model does not take "
            f"({sound.container}). It hears {limits.formats}."
        )
    return AudioContent(
        url=_data_url(media_type, data),
        alt=file.filename,
        seconds=sound.seconds,
        facts=f"{length(sound.seconds)}, {sound.rate} Hz, {_channels(sound.channels)}",
    )


def _channels(count: int) -> str:
    return {1: "mono", 2: "stereo"}.get(count, f"{count} channels")
