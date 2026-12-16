"""The engine loop, with a focus on how it carries images through a tool turn.

No model and no platform: a scripted fake provider returns a canned sequence of
turns, and a fake tool returns a `ToolResult` carrying an image. These tests pin
the vision plumbing the issue called "the real work" — a tool's image becomes
model *input* on the next turn, then the pixels are evicted from the transcript
once the model has answered, so a viewed image is never re-sent.
"""

import json
import logging
import re
from datetime import UTC

import httpx
import pytest

from basecradle_harness import (
    Engine,
    EngineError,
    FrameSampling,
    ImageContent,
    Message,
    ProviderAuthError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderServerError,
    Tool,
    ToolCall,
    ToolRegistry,
    ToolResult,
    VideoContent,
)
from basecradle_harness._retry import RETRY_BUDGET_SECONDS
from tests.conftest import is_retry, plain


class ScriptedProvider:
    """A `Provider` that replays a fixed list of assistant turns, one per call.

    It records the `messages` it was handed on each call, so a test can assert
    what the model actually saw (e.g. an image part) on a given turn.
    """

    def __init__(self, *replies: Message) -> None:
        self._replies = list(replies)
        self.seen: list[list[Message]] = []

    def chat(self, messages, tools=None):
        self.seen.append([_clone(m) for m in messages])
        return self._replies.pop(0)


def _clone(message: Message) -> Message:
    """A shallow snapshot of a turn, so later mutation (eviction) doesn't rewrite history."""
    return Message(
        role=message.role,
        content=message.content,
        tool_calls=list(message.tool_calls),
        tool_call_id=message.tool_call_id,
        images=list(message.images),
        videos=list(message.videos),
        injected=message.injected,
    )


class ViewTool(Tool):
    """A fake 'view' tool: returns text plus one image, like the assets tool's view."""

    name = "view"
    description = "Look at an image."

    def run(self, **kwargs):
        return ToolResult(
            text="Looking at cat.png now.",
            images=[ImageContent(url="data:image/png;base64,AAAA", alt="cat.png")],
        )


class EchoTool(Tool):
    """A fake plain tool: returns a string, the common case."""

    name = "echo"
    description = "Echo."

    def run(self, **kwargs):
        return "echoed"


def _engine(provider, tool):
    registry = ToolRegistry()
    registry.register(tool)
    return Engine(provider, registry)


def test_a_tool_image_becomes_model_input_on_the_next_turn():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="It's a tabby cat."),
    )
    engine = _engine(provider, ViewTool())

    reply = engine.run([Message.user("look at cat.png")])

    assert reply.content == "It's a tabby cat."
    # On the SECOND provider call, the model saw the injected image turn.
    second_call = provider.seen[1]
    image_turn = next(m for m in second_call if m.images)
    assert image_turn.role == "user"
    assert image_turn.images[0].url == "data:image/png;base64,AAAA"
    assert image_turn.content == "(Showing image: cat.png)"


def test_viewed_image_pixels_are_evicted_after_the_reply():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="A cat."),
    )
    engine = _engine(provider, ViewTool())
    history = [Message.user("look")]

    engine.run(history)

    # The injected image turn survives as a breadcrumb, but its pixels are gone —
    # so the next turn (or a reload) never re-sends the image.
    image_turn = next(m for m in history if m.content == "(Showing image: cat.png)")
    assert image_turn.images == []
    assert not any(m.images for m in history)


def test_the_tool_result_text_is_the_tool_message():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="done"),
    )
    engine = _engine(provider, ViewTool())
    history = [Message.user("look")]

    engine.run(history)

    tool_turn = next(m for m in history if m.role == "tool")
    assert tool_turn.content == "Looking at cat.png now."


# --- the view-path vision gate (issue #316) ----------------------------------


class NoVisionProvider(ScriptedProvider):
    """A model that *definitely* has no image input — `supports_vision()` says so.

    Extends the scripted provider only by answering the vision capability, so the
    engine's gate has a definite `False` to act on (the `z-ai/glm-5.2` case).
    """

    provider = "openrouter"
    model = "z-ai/glm-5.2"

    def supports_vision(self):
        return False


class BlindVisionProbeProvider(ScriptedProvider):
    """Vision capability can't be read — the read raises. The gate must fail open."""

    def supports_vision(self):
        raise RuntimeError("modality metadata unavailable")


def test_a_no_vision_model_gets_a_note_not_the_pixels():
    """A text-only model that calls `view` is never handed the pixels (issue #316).

    The image would otherwise be serialized onto the wire (post-#313 the Chat surface sends it),
    where a text-only endpoint rejects or drops it. So the engine withholds the pixels and stands
    an honest note in their place — no image on the second call, and the caption never promises a
    view the model can't have.
    """
    provider = NoVisionProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="I can't see it, but the description says it's a cat."),
    )
    engine = _engine(provider, ViewTool())
    history = [Message.user("look at cat.png")]

    reply = engine.run(history)

    assert reply.content == "I can't see it, but the description says it's a cat."
    # No pixels anywhere — not on the second provider call, not in the persisted transcript.
    assert not any(m.images for m in provider.seen[1])
    assert not any(m.images for m in history)
    # The stand-in note replaces the caption: it names the file and says it was described, not shown.
    note = next(m for m in history if m.role == "user" and m.injected)
    assert (
        note.content == "(No image input on this model — cat.png was described above, not shown.)"
    )
    assert note.images == []


def test_the_no_vision_note_is_injected_so_recovery_never_treats_it_as_a_boundary():
    """The stand-in note rides `injected=True`, exactly as the image turn does (issue #297).

    An injected `user` turn is a turn's own work, not a new turn of the conversation, so the
    recovery classifier and the compactor must not read it as a boundary.
    """
    provider = NoVisionProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="ok"),
    )
    engine = _engine(provider, ViewTool())
    history = [Message.user("look")]

    engine.run(history)

    note = next(m for m in history if "was described above" in (m.content or ""))
    assert note.injected is True


def test_a_no_vision_model_logs_the_withheld_image_loudly(caplog):
    """A silent degrade is a defect (#293) — the swap is a greppable WARNING naming file + model."""
    provider = NoVisionProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="ok"),
    )
    engine = _engine(provider, ViewTool())

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        engine.run([Message.user("look")])

    line = next(r.getMessage() for r in caplog.records if "withheld" in r.getMessage())
    # The head is byte-frozen: a dashboard query greps it and lives outside this repo, where no
    # test and no code search can see it (#414 repainted two heads and broke a paged alarm).
    assert line.startswith("view image withheld from a model with no vision ")
    assert "cat.png" in line
    assert "z-ai/glm-5.2" in line


def test_the_tool_result_still_carries_the_description_for_a_no_vision_model():
    """Withholding the pixels never withholds the *text* — the tool result is untouched.

    The description the model reads instead of the picture rides the tool result, so a text-only
    model is not left blind: it still gets everything the tool said about the file.
    """
    provider = NoVisionProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="ok"),
    )
    engine = _engine(provider, ViewTool())
    history = [Message.user("look")]

    engine.run(history)

    tool_turn = next(m for m in history if m.role == "tool")
    assert tool_turn.content == "Looking at cat.png now."  # the fake tool's text, unmodified


def test_the_gate_fails_open_when_vision_capability_cannot_be_read():
    """A raising `supports_vision()` shows the image exactly as before (issue #228's fail-open)."""
    provider = BlindVisionProbeProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="a cat"),
    )
    engine = _engine(provider, ViewTool())

    engine.run([Message.user("look")])

    # Assert on the second provider call's snapshot — the pixels are evicted from `history` after
    # the reply, so the only place they are observable is what the model actually saw.
    image_turn = next(m for m in provider.seen[1] if m.images)
    assert image_turn.content == "(Showing image: cat.png)"
    assert image_turn.images[0].url == "data:image/png;base64,AAAA"


# --- the three video tiers (issue #471) --------------------------------------


def _clip_bytes():
    """A real 3-second MP4, encoded here — the frames tier decodes what it is given, for real."""
    from tests.test_video import make_video

    return make_video(seconds=3)


class WatchTool(Tool):
    """A fake `watch_video`: returns text plus one clip, like the real tool."""

    name = "watch_video"
    description = "Watch a video."

    def __init__(self, sampling=None):
        self._sampling = sampling or FrameSampling()

    def run(self, **kwargs):
        import base64

        return ToolResult(
            text="clip.mp4 — 3.0s, 24 fps, 160x120",
            videos=[
                VideoContent(
                    url="data:video/mp4;base64," + base64.b64encode(_clip_bytes()).decode(),
                    alt="clip.mp4",
                    content_type="video/mp4",
                    sampling=self._sampling,
                )
            ],
        )


class VideoProvider(ScriptedProvider):
    """A model that takes video natively — the only case that gets the clip itself."""

    provider = "openrouter"
    model = "google/gemini-video"

    def supports_video(self):
        return True

    def supports_vision(self):
        return True


class VisionOnlyProvider(ScriptedProvider):
    """A model that takes images but not video — the sampled-frames tier."""

    provider = "openrouter"
    model = "openai/gpt-vision"

    def supports_video(self):
        return False

    def supports_vision(self):
        return True


def _watch_reply(*, text="described"):
    return (
        Message.assistant(tool_calls=[ToolCall(id="c1", name="watch_video", arguments={})]),
        Message.assistant(content=text),
    )


def test_a_video_model_is_handed_the_clip_itself():
    provider = VideoProvider(*_watch_reply())
    engine = _engine(provider, WatchTool())

    engine.run([Message.user("watch it")])

    turn = next(m for m in provider.seen[1] if m.videos)
    assert turn.role == "user" and turn.injected is True
    assert turn.content == "(Showing video: clip.mp4)"
    assert turn.videos[0].url.startswith("data:video/mp4;base64,")
    assert not turn.images  # a native-video turn carries no frames


def test_a_native_video_window_is_applied_and_the_caption_names_what_was_sent():
    """Issue #482, the founder's ruling: the window an agent asks for is actually cut, not noted.

    Before it, `start`/`end` narrowed the sampled-frames tier only — so an agent on a video-native
    brain paid the whole clip's tokens on every look and got an account of all of it, which is
    *less* capable than a vision-only peer making the identical call (#481 named that; this fixes
    it). The caption states the window that was really sent, never the one that was asked for.
    """
    provider = VideoProvider(*_watch_reply())
    engine = _engine(provider, WatchTool(FrameSampling(start=1, end=2)))

    engine.run([Message.user("watch it")])

    turn = next(m for m in provider.seen[1] if m.videos)
    assert turn.content == "(Showing video: clip.mp4 — trimmed to the 1s-2s window you asked for.)"
    # The clip on the wire is the cut, and it is shorter than the 3s fixture.
    from basecradle_harness._video import decode_data_url, probe

    assert probe(decode_data_url(turn.videos[0].url)).duration_s < 2.0


def test_a_window_that_cannot_be_cut_falls_back_to_the_whole_clip_and_says_so():
    """Issue #481's clause is the #482 fallback: never a silent whole-clip send.

    `BrokenClipTool` returns bytes no decoder can read, so the trim cannot be made. The clip still
    goes — that is what the tier can do — and the caption is explicit that the window was not
    applied, rather than leaving the agent reasoning about a perception it did not have.
    """
    provider = VideoProvider(*_watch_reply())
    engine = _engine(provider, BrokenClipTool(FrameSampling(start=1, end=2)))

    engine.run([Message.user("watch it")])

    turn = next(m for m in provider.seen[1] if m.videos)
    assert turn.content == (
        "(Showing video: broken.mp4 — the whole clip: the start/end window you asked for (1s-2s) "
        "narrows sampled frames only.)"
    )


def test_a_vision_only_model_is_handed_sampled_frames_instead():
    provider = VisionOnlyProvider(*_watch_reply())
    engine = _engine(provider, WatchTool())

    engine.run([Message.user("watch it")])

    turn = next(m for m in provider.seen[1] if m.images)
    assert not turn.videos  # the clip itself never reaches a model that cannot take one
    # 3s at every=1 → t=0,1,2 and the tail.
    assert len(turn.images) == 4
    assert all(i.url.startswith("data:image/jpeg;base64,") for i in turn.images)
    assert turn.content.startswith("(Showing 4 frames of clip.mp4")
    assert "t=0.0s, t=1.0s, t=2.0s" in turn.content


def test_the_frames_tier_honors_the_window_the_agent_asked_for():
    provider = VisionOnlyProvider(*_watch_reply())
    engine = _engine(provider, WatchTool(FrameSampling(every=1, start=1, end=2)))

    engine.run([Message.user("watch the middle")])

    turn = next(m for m in provider.seen[1] if m.images)
    assert [i.alt for i in turn.images] == ["clip.mp4 t=1.0s", "clip.mp4 t=2.0s"]


def test_a_text_only_model_gets_the_honest_caption_and_a_loud_warning(caplog):
    provider = NoVisionProvider(*_watch_reply())
    engine = _engine(provider, WatchTool())
    history = [Message.user("watch it")]

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        engine.run(history)

    assert not any(m.videos or m.images for m in provider.seen[1])
    note = next(m for m in history if m.role == "user" and m.injected)
    assert (
        note.content == "(No image input on this model — clip.mp4 was described above, not shown.)"
    )
    line = next(r.getMessage() for r in caplog.records if "withheld" in r.getMessage())
    # Its own head, not the image one generalized: two different events, two independent consumers.
    assert line.startswith("watch video withheld from the model ")
    assert "clip.mp4" in line and "z-ai/glm-5.2" in line
    assert line.endswith(" reason=no_image_input")


class BrokenClipTool(Tool):
    """A clip whose bytes will not decode — the sampling-failure and trim-failure path."""

    name = "watch_video"
    description = "Watch a video."

    def __init__(self, sampling: FrameSampling | None = None):
        self._sampling = sampling or FrameSampling()

    def run(self, **kwargs):
        return ToolResult(
            text="broken.mp4",
            videos=[
                VideoContent(
                    url="data:video/mp4;base64,AAAA",
                    alt="broken.mp4",
                    sampling=self._sampling,
                )
            ],
        )


def test_a_clip_that_will_not_decode_degrades_to_a_caption_rather_than_crashing(caplog):
    """A corrupt file costs the *frames*, never the wake — and it says which failure it was.

    The caption is deliberately not the no-vision one: telling a vision-capable model that it
    "has no image input" would have it reason about its own capabilities instead of a broken file.
    """
    provider = VisionOnlyProvider(*_watch_reply())
    engine = _engine(provider, BrokenClipTool())
    history = [Message.user("watch it")]

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        reply = engine.run(history)

    assert reply.content == "described"
    note = next(m for m in history if m.role == "user" and m.injected)
    assert "broken.mp4 could not be sampled into frames" in note.content
    assert "No image input" not in note.content
    assert note.injected is True
    line = next(r.getMessage() for r in caplog.records if "withheld" in r.getMessage())
    assert line.startswith("watch video withheld from the model ")
    assert "could not sample frames" in line  # a bad file, not a model without image input


def test_video_payloads_are_evicted_after_the_reply_exactly_as_pixels_are():
    """An un-evicted clip would dominate every later turn of the timeline, forever."""
    provider = VideoProvider(*_watch_reply())
    engine = _engine(provider, WatchTool())
    history = [Message.user("watch it")]

    engine.run(history)

    turn = next(m for m in history if m.content == "(Showing video: clip.mp4)")
    assert turn.videos == []
    assert not any(m.videos or m.images for m in history)
    assert '"videos"' not in json.dumps([m.to_dict() for m in history])  # nothing base64 persists


def test_frames_are_evicted_after_the_reply_too():
    provider = VisionOnlyProvider(*_watch_reply())
    engine = _engine(provider, WatchTool())
    history = [Message.user("watch it")]

    engine.run(history)

    assert not any(m.images or m.videos for m in history)


def test_a_turn_returning_both_a_picture_and_a_clip_injects_one_turn_per_medium():
    """Never a `user` turn spliced between two tool results — that shape is a provider 400."""
    provider = VideoProvider(
        Message.assistant(
            tool_calls=[
                ToolCall(id="c1", name="view", arguments={}),
                ToolCall(id="c2", name="watch_video", arguments={}),
            ]
        ),
        Message.assistant(content="both seen"),
    )
    registry = ToolRegistry()
    registry.register(ViewTool())
    registry.register(WatchTool())
    engine = Engine(provider, registry)

    engine.run([Message.user("look and watch")])

    roles = [m.role for m in provider.seen[1]]
    first_tool, last_tool = roles.index("tool"), len(roles) - 1 - roles[::-1].index("tool")
    assert set(roles[first_tool : last_tool + 1]) == {"tool"}  # results are uninterrupted
    injected = [m for m in provider.seen[1] if m.injected]
    assert [m.content for m in injected] == [
        "(Showing video: clip.mp4)",
        "(Showing image: cat.png)",
    ]


class AlwaysViewProvider:
    """Calls the view tool while tools are offered; answers in text once they're withheld.

    Drives the loop to the budget, then settles on the engine's out-of-budget reserve call
    (``tools=None``) so a viewed image is exercised on the reserve path too.
    """

    def chat(self, messages, tools=None):
        if tools is None:
            return Message.assistant(content="Out of steps; here's the summary.")
        return Message.assistant(tool_calls=[ToolCall(id="c", name="view", arguments={})])


def _is_counter(m: Message) -> bool:
    return m.role == "system" and bool(m.content) and bool(re.search(r"Step \d+ of \d+", m.content))


def test_images_are_evicted_even_when_the_step_limit_is_hit():
    """The eviction guarantee holds when the budget is spent (try/finally), not just on success."""
    registry = ToolRegistry()
    registry.register(ViewTool())
    engine = Engine(AlwaysViewProvider(), registry, max_steps=2)
    history = [Message.user("look")]

    reply = engine.run(history)  # the reserve summary, not an EngineError

    assert reply.content == "Out of steps; here's the summary."
    # No base64 lingers in the mutated-in-place transcript to be re-sent next turn.
    assert not any(m.images for m in history)


class ReserveBlowsUpProvider:
    """Calls the view tool while budgeted; the out-of-budget reserve call itself raises."""

    def chat(self, messages, tools=None):
        if tools is None:
            raise RuntimeError("reserve call blew up")
        return Message.assistant(tool_calls=[ToolCall(id="c", name="view", arguments={})])


def test_reserve_failure_still_evicts_images_and_raises():
    """When the reserve call itself errors, EngineError raises and images still evict (finally)."""
    registry = ToolRegistry()
    registry.register(ViewTool())
    engine = Engine(ReserveBlowsUpProvider(), registry, max_steps=2)
    history = [Message.user("look")]

    with pytest.raises(EngineError):
        engine.run(history)

    assert not any(m.images for m in history)


class ReserveReturnsToolCallProvider:
    """Never stops calling a tool — even the reserve call answers with a lone tool call, no text.

    Models a server-tool agent: `tools=None` withholds the harness's function tools but a
    server-side built-in can still resolve, and the model can come back with no usable text.
    """

    def chat(self, messages, tools=None):
        return Message.assistant(tool_calls=[ToolCall(id="c", name="echo", arguments={})])


def test_reserve_reply_with_no_text_raises_and_persists_no_dangling_tool_call():
    """A textless reserve reply (a lone tool call) falls back to EngineError, and its dangling
    assistant tool-call turn is NOT persisted — else the next wake's transcript is malformed."""
    engine = _engine(ReserveReturnsToolCallProvider(), EchoTool())
    engine.max_steps = 2
    history = [Message.user("go")]

    with pytest.raises(EngineError, match="produced no text"):
        engine.run(history)

    # The transcript must not end on an assistant turn with tool_calls and no following tool
    # result — every persisted assistant tool-call turn is answered by a tool turn.
    for i, m in enumerate(history):
        if m.role == "assistant" and m.tool_calls:
            assert i + 1 < len(history) and history[i + 1].role == "tool"


class ReserveTextPlusToolCallProvider:
    """Budgeted turns call a tool; the reserve turn answers with text AND a stray tool call."""

    def chat(self, messages, tools=None):
        if tools is None:
            return Message.assistant(
                content="Here's my progress.",
                tool_calls=[ToolCall(id="stray", name="echo", arguments={})],
            )
        return Message.assistant(tool_calls=[ToolCall(id="c", name="echo", arguments={})])


def test_reserve_summary_persists_text_only_dropping_stray_tool_calls():
    """A reserve reply with text keeps the text but drops any stray tool calls, so the persisted
    turn is a clean assistant text turn (no dangling tool-call to poison the next wake)."""
    engine = _engine(ReserveTextPlusToolCallProvider(), EchoTool())
    engine.max_steps = 2
    history = [Message.user("go")]

    reply = engine.run(history)

    assert reply.content == "Here's my progress."
    assert reply.tool_calls == []  # the stray call was dropped
    assert history[-1] is reply and history[-1].tool_calls == []


def test_a_plain_string_tool_injects_no_image_turn():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="echo", arguments={})]),
        Message.assistant(content="ok"),
    )
    engine = _engine(provider, EchoTool())
    history = [Message.user("echo please")]

    engine.run(history)

    # No image turns at all — a str tool result behaves exactly as it always has.
    assert not any(m.images for m in history)
    # The step-counter notes are filtered out; the underlying flow is unchanged.
    assert [m.role for m in history if not _is_counter(m)] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


# --- the live step counter (issue #243) --------------------------------------


def _counters(history):
    return [m for m in history if _is_counter(m)]


def test_a_step_counter_note_precedes_every_provider_call():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="echo", arguments={})]),
        Message.assistant(content="done"),
    )
    engine = _engine(provider, EchoTool())
    history = [Message.user("go")]

    engine.run(history)

    # Two provider calls → two counter notes, and each lands immediately before its call.
    counters = _counters(history)
    assert [c.content.splitlines()[-1] for c in counters] == ["Step 1 of 24.", "Step 2 of 24."]
    # The note is a trailing system turn: the assistant reply follows right after it.
    idx = history.index(counters[0])
    assert history[idx + 1].role == "assistant"


def test_the_counter_note_carries_a_fresh_timestamp():
    from datetime import datetime

    stamp = datetime(2026, 7, 4, 20, 4, 12, tzinfo=UTC)
    provider = ScriptedProvider(Message.assistant(content="done"))
    engine = Engine(provider, ToolRegistry(), clock=lambda: stamp)
    history = [Message.user("go")]

    engine.run(history)

    note = _counters(history)[0].content
    assert note.startswith("Current Time: 2026-07-04 20:04:12 UTC")
    assert note.endswith("Step 1 of 24.")


def test_the_counter_escalates_in_the_final_stretch():
    # With a budget of 3, every step is within the last 5 → the escalation guidance shows.
    provider = ScriptedProvider(Message.assistant(content="done"))
    engine = Engine(provider, ToolRegistry(), max_steps=3)
    history = [Message.user("go")]

    engine.run(history)

    note = _counters(history)[0].content
    assert "Step 1 of 3." in note
    assert "running low" in note
    assert "final action step" in note  # tells it to land with a text reply


def test_counter_notes_persist_as_a_ledger_and_are_not_evicted():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="view", arguments={})]),
        Message.assistant(content="done"),
    )
    engine = _engine(provider, ViewTool())
    history = [Message.user("look")]

    engine.run(history)

    # The image pixels are evicted, but the (tiny) counter notes stay as the step ledger.
    assert not any(m.images for m in history)
    assert len(_counters(history)) == 2


# --- per-step logging (issue #244) -------------------------------------------


def test_each_step_logs_its_tools_and_a_final_summary_line(caplog):
    import logging

    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="echo", arguments={})]),
        Message.assistant(content="done"),
    )
    engine = _engine(provider, EchoTool())

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        engine.run([Message.user("go")])

    messages = [r.getMessage() for r in caplog.records]
    assert any("step 1/24: tools=echo" in m for m in messages)
    assert any("step 2/24: final reply" in m for m in messages)
    assert any("wake used 2/24 steps" in m for m in messages)


def test_a_capped_wake_logs_the_reserve_summary_marker(caplog):
    import logging

    class Loops:
        def chat(self, messages, tools=None):
            if tools is None:
                return Message.assistant(content="summary")
            return Message.assistant(tool_calls=[ToolCall(id="c", name="echo", arguments={})])

    engine = _engine(Loops(), EchoTool())
    engine.max_steps = 2

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        engine.run([Message.user("go")])

    assert any("wake used 2/2 steps + reserve summary" in r.getMessage() for r in caplog.records)


# --- per-tool logging (issue #272) -------------------------------------------


class BoomTool(Tool):
    """A fake tool that always fails — the failure the model reads, and the operator never saw."""

    name = "boom"
    description = "Fail."

    def run(self, **kwargs):
        raise RuntimeError("the kettle exploded")


def test_a_tool_run_logs_one_info_line_naming_it_and_its_outcome(caplog):
    import logging

    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="echo", arguments={})]),
        Message.assistant(content="done"),
    )
    engine = _engine(provider, EchoTool())

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        engine.run([Message.user("go")])

    line = next(m for m in _messages(caplog) if m.startswith("tool end "))
    assert "name=echo" in line
    assert "outcome=ok" in line
    assert re.search(r"duration=\d+\.\d\ds", line)


def test_a_failing_tool_logs_the_error_at_warning_and_still_answers_the_model(caplog):
    import logging

    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="boom", arguments={})]),
        Message.assistant(content="recovered"),
    )
    engine = _engine(provider, BoomTool())
    history = [Message.user("go")]

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        engine.run(history)

    assert any("outcome=error" in m for m in _messages(caplog))
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("name=boom" in m and "the kettle exploded" in m for m in warnings)
    # The model still reads the failure as the tool's result — the log is additive, not a swap.
    result = next(m for m in history if m.role == "tool")
    assert "the kettle exploded" in result.content


def test_an_unknown_tool_call_is_logged_as_a_failed_tool_run(caplog):
    import logging

    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="nonesuch", arguments={})]),
        Message.assistant(content="ok"),
    )
    engine = Engine(provider, ToolRegistry())

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        engine.run([Message.user("go")])

    assert any("name=nonesuch" in m and "outcome=error" in m for m in _messages(caplog))


def test_the_engine_counts_the_steps_and_turns_it_spent_for_the_wakes_end_line():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="echo", arguments={})]),
        Message.assistant(content="done"),
        Message.assistant(content="done again"),
    )
    engine = _engine(provider, EchoTool())

    assert (engine.steps_used, engine.turns_run) == (0, 0)
    engine.run([Message.user("go")])

    # Two provider calls → two steps, one turn.
    assert (engine.steps_used, engine.turns_run) == (2, 1)

    # Both counters are cumulative across a process's runs, which is what makes them the *wake's*
    # usage (one wake, one engine). A wake takes a turn per item, so the turn count is what keeps
    # a legitimate multi-item wake's step total from reading as a blown per-turn budget.
    engine.run([Message.user("again")])
    assert (engine.steps_used, engine.turns_run) == (3, 2)


def _messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records]


# --- server-side built-in called as a function (issue #245) ------------------


def test_a_server_builtin_called_as_a_function_gets_targeted_guidance():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="web_search", arguments={})]),
        Message.assistant(content="ok"),
    )
    engine = Engine(provider, ToolRegistry(), server_builtins=["web_search"])
    history = [Message.user("look it up")]

    engine.run(history)

    result = next(m for m in history if m.role == "tool")
    assert "runs server-side" in result.content
    assert "Do not retry" in result.content
    assert "no tool named" not in result.content  # not the generic error


def test_an_unknown_tool_still_gets_the_generic_error():
    provider = ScriptedProvider(
        Message.assistant(tool_calls=[ToolCall(id="c1", name="nonesuch", arguments={})]),
        Message.assistant(content="ok"),
    )
    engine = Engine(provider, ToolRegistry(), server_builtins=["web_search"])
    history = [Message.user("go")]

    engine.run(history)

    result = next(m for m in history if m.role == "tool")
    assert "no tool named 'nonesuch'" in result.content


# --- bounded retry of a truncated / unparseable provider response (issue #259) ---


class FlakyProvider:
    """Raises `ProviderResponseError` on its first `fails` calls, then returns `reply`.

    Models the observed GLM-5.2 flake: a provider call that comes back unparseable (a truncated
    body / EOF-mid-JSON) and then, re-issued, succeeds. Records how many times it was called.
    """

    def __init__(self, fails: int, reply: Message) -> None:
        self._fails = fails
        self._reply = reply
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls <= self._fails:
            raise ProviderResponseError(f"EOF while parsing a value (call {self.calls})")
        return self._reply


class AlwaysTruncatedProvider:
    """Every call comes back unparseable — the wedged case the retry must still bound."""

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        raise ProviderResponseError(f"EOF while parsing a value (call {self.calls})")


class AuthFailingProvider:
    """Raises a *permanent* provider error — the class the retry must NOT re-attempt."""

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        raise ProviderAuthError("bad key", status_code=401)


class RateLimitedProvider:
    """Raises 429 on its first `fails` calls, then returns `reply` (issue #506).

    A routed upstream momentarily at capacity — transient since #506, and the reversal of a
    deliberate exclusion: OpenRouter re-routes on the re-issued request, so one pinned upstream's
    429 is not a statement about the pool.
    """

    def __init__(self, fails: int = 99, reply: Message | None = None, retry_after=None) -> None:
        self._fails = fails
        self._reply = reply or Message.assistant(content="the real answer")
        self._retry_after = retry_after
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls <= self._fails:
            raise ProviderRateLimitError(
                "slow down", status_code=429, retry_after=self._retry_after
            )
        return self._reply


def _no_sleep():
    """A sleep spy: records the backoff delays it was asked to wait, and never actually sleeps."""
    delays: list[float] = []
    return delays, delays.append


def test_a_truncated_response_is_retried_then_succeeds():
    """The first attempt fails validation, the retry succeeds — the engine returns the reply
    instead of aborting the wake (issue #259, definition-of-done point 1)."""
    provider = FlakyProvider(fails=1, reply=Message.assistant(content="the real answer"))
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), sleep=spy)
    history = [Message.user("hi")]

    reply = engine.run(history)

    assert reply.content == "the real answer"
    assert provider.calls == 2  # one failure, one success
    assert delays == [0.5]  # exactly one backoff, at the base delay


def test_retries_are_bounded_and_the_last_error_propagates():
    """When every attempt fails, the engine gives up after response_retries+1 tries and re-raises
    the ProviderResponseError — the wake then aborts cleanly (definition-of-done point 1/2)."""
    provider = AlwaysTruncatedProvider()
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=2, sleep=spy)

    with pytest.raises(ProviderResponseError):
        engine.run([Message.user("hi")])

    assert provider.calls == 3  # 1 initial + 2 retries
    assert delays == [0.5, 1.0]  # a backoff before each retry, scaled by attempt


def test_the_give_up_leaves_a_diagnosable_log_trail(caplog):
    """On exhaustion the engine logs a WARNING per retry and the call's own ERROR ``outcome=failed``
    line naming the fault and the attempt count, so a dropped wake is diagnosable from logs alone
    (definition-of-done point 2; issue #782 made the give-up a structured line, not prose)."""
    provider = AlwaysTruncatedProvider()
    _delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=2, sleep=spy)

    with (
        caplog.at_level("WARNING", logger="basecradle_harness"),
        pytest.raises(ProviderResponseError),
    ):
        engine.run([Message.user("hi")])

    warnings = [r for r in caplog.records if is_retry(r.getMessage())]
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(warnings) == 2  # one per retry attempt
    assert [w.levelname for w in warnings] == ["WARNING", "WARNING"]
    # The shared grammar since issue #506: a brain retry, a rerank retry and a describe retry read
    # identically in one journal, as `outcome=retrying`, which no column counts as a call (#782).
    assert "attempt=1/3 reason=invalid_response" in warnings[0].getMessage()
    assert "attempt=2/3 reason=invalid_response" in warnings[1].getMessage()
    assert len(errors) == 1  # the final give-up, and nothing else at ERROR
    final = plain(errors[0].getMessage())
    assert final.startswith("llm end provider=") and " purpose=main " in final
    assert " outcome=failed attempt=3/3 reason=invalid_response " in final
    assert " step=1/" in final  # where the wake died
    assert "tokens_in=" not in final and "cost=" not in final  # no usage to price


class ServerErrorProvider:
    """Raises a 5xx on its first `fails` calls, then returns `reply` (issue #284).

    The provider failing on *its own side*: the request was well-formed and nothing about it will
    be improved by changing it, so re-issuing the identical call is exactly right.
    """

    def __init__(self, fails: int, reply: Message, status: int = 500) -> None:
        self._fails = fails
        self._reply = reply
        self._status = status
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls <= self._fails:
            raise ProviderServerError(f"boom (call {self.calls})", status_code=self._status)
        return self._reply


def test_a_provider_5xx_is_retried_then_succeeds():
    """A 5xx is the provider saying "my fault, not yours" — transient, so the engine re-requests it
    rather than aborting the wake (issue #284).

    This is what the retry is *for*: a wake marks each item **seen before** it calls the model, so an
    aborted wake does not merely fail — it drops the peer's message permanently, with no later wake
    to retry it. A bounded retry costs cents against the worst failure class the platform has.
    """
    provider = ServerErrorProvider(fails=1, reply=Message.assistant(content="the real answer"))
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), sleep=spy)

    reply = engine.run([Message.user("hi")])

    assert reply.content == "the real answer"
    assert provider.calls == 2  # failed once, retried, succeeded
    assert delays == [0.5]  # one backoff


@pytest.mark.parametrize("status", [500, 502, 503, 529])
def test_every_5xx_is_transient_whatever_the_status(status):
    """The whole 5xx range is the server's own fault — not a curated list of statuses someone
    remembered. Anthropic's 529 (overloaded) is in here precisely because a hand-kept list would
    have missed it."""
    provider = ServerErrorProvider(fails=1, reply=Message.assistant(content="ok"), status=status)
    _, spy = _no_sleep()

    assert Engine(provider, ToolRegistry(), sleep=spy).run([Message.user("hi")]).content == "ok"
    assert provider.calls == 2


def test_a_5xx_that_never_clears_is_still_bounded():
    """A genuinely-down provider must not be retried forever — the bound holds, and the wake aborts
    cleanly with the 5xx rather than hanging."""
    provider = ServerErrorProvider(fails=99, reply=Message.assistant(content="never"))
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=2, sleep=spy)

    with pytest.raises(ProviderServerError):
        engine.run([Message.user("hi")])

    assert provider.calls == 3  # response_retries + 1
    assert delays == [0.5, 1.0]


def test_the_5xx_retry_says_which_fault_it_hit(caplog):
    """A journal must distinguish the two transient faults — "unparseable body" and "the provider
    fell over" are different operational problems, and a single generic line would conflate them."""
    provider = ServerErrorProvider(fails=1, reply=Message.assistant(content="ok"), status=503)
    _, spy = _no_sleep()

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        Engine(provider, ToolRegistry(), sleep=spy).run([Message.user("hi")])

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("reason=server_error" in m for m in warnings), warnings


def test_a_rate_limit_is_retried_and_recovers(caplog):
    """429 is transient since issue #506 — and the reversal is the point.

    It was excluded deliberately ("hammering a rate-limited endpoint only deepens the hole"), which
    is right for an unbounded retry against one server and wrong for a *router*: OpenRouter
    re-routes on the re-issued request. The live evidence came from the memory path — four reranks
    lost to 429s that cleared in about a second — and this is the same taxonomy line, so the brain
    call takes it too.
    """
    provider = RateLimitedProvider(fails=1)
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), sleep=spy)

    with caplog.at_level("WARNING", logger="basecradle_harness"):
        reply = engine.run([Message.user("hi")])

    assert reply.content == "the real answer"
    assert provider.calls == 2
    # The *shared* schedule, not the 0.5s server-hiccup beat: a rate limit is a capacity window a
    # half-second does not outlast.
    assert delays == [1.0]
    line = next(r.getMessage() for r in caplog.records if is_retry(r.getMessage()))
    assert "reason=rate_limited" in line and "next_in=1.00s" in line


def test_a_rate_limits_own_retry_after_wins_and_is_clamped_to_the_budget():
    """The vendor's number beats the schedule, and the budget beats the vendor's number.

    A hint larger than the whole budget **still retries** rather than giving up: the re-issued
    request is re-routed, so the wait one limited upstream asked for is not the wait a different
    pinned upstream needs. Giving up there would hand one vendor's bad minute the power to fail the
    wake.
    """
    provider = RateLimitedProvider(fails=1, retry_after=30)
    delays, spy = _no_sleep()

    assert Engine(provider, ToolRegistry(), sleep=spy).run([Message.user("hi")]).content
    assert delays == [RETRY_BUDGET_SECONDS]


def test_the_total_sleep_of_a_retry_loop_is_bounded_by_the_budget():
    """Attempts bound the count; the budget bounds the **wall clock** — the half that used to grow.

    An operator who raises `HARNESS_RESPONSE_RETRIES` used to buy an unbounded arithmetic backoff
    (0.5s, 1.0s, 1.5s, …). The sleep total is now capped whatever the count, which is the
    total-time deadline `_TRANSIENT`'s own note called for.
    """
    provider = RateLimitedProvider()
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=9, sleep=spy)

    with pytest.raises(ProviderRateLimitError):
        engine.run([Message.user("hi")])

    assert provider.calls == 10
    assert sum(delays) <= RETRY_BUDGET_SECONDS


def test_a_permanent_provider_error_is_not_retried():
    """A permanent failure (auth) is never re-attempted — retrying it only repeats it, so it
    propagates on the first raise with no backoff (definition-of-done: only the response class)."""
    provider = AuthFailingProvider()
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=5, sleep=spy)

    with pytest.raises(ProviderAuthError):
        engine.run([Message.user("hi")])

    assert provider.calls == 1  # not retried
    assert delays == []  # no backoff


def test_response_retries_zero_disables_the_retry():
    """response_retries=0 → a single attempt, no retry — the pre-issue behavior, opt-in."""
    provider = AlwaysTruncatedProvider()
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=0, sleep=spy)

    with pytest.raises(ProviderResponseError):
        engine.run([Message.user("hi")])

    assert provider.calls == 1
    assert delays == []


# === The transport class: a read timeout is a blip, not the end of a wake (issue #545) ========


def _transport_error(message: str, cause: BaseException | None) -> ProviderConnectionError:
    """A `ProviderConnectionError` chained exactly as an adapter chains one.

    The chaining is the fixture, not decoration: `_retry.connection_reason` reads ``timeout`` versus
    ``transport`` off the cause, so a double that raises an unchained error would prove the retry
    and quietly fail to prove the word.
    """
    exc = ProviderConnectionError(message)
    exc.__cause__ = cause
    return exc


class TransportFailingProvider:
    """Fails in transport on its first `fails` calls, then answers (issue #545).

    `cause` is what the adapter chained — a raw ``httpx`` failure for the `openrouter` shape, a
    vendor wrapper around one for the `openai` shape, ``None`` for a bare connect drop.
    """

    def __init__(self, cause, *, fails: int = 1, reply: Message | None = None) -> None:
        self._cause = cause
        self._fails = fails
        self._reply = reply or Message.assistant(content="the real answer")
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls <= self._fails:
            raise _transport_error(
                "Could not reach OpenRouter: The read operation timed out", self._cause
            )
        return self._reply


def test_a_read_timeout_is_retried_then_succeeds(caplog):
    """The wake @glm-5.2 lost on 2026-09-20, survived.

    `Retry`'s own reason set has named ``timeout`` retryable since it shipped, and the reranker and
    the describer both honored it — only the engine's ``except`` could not reach the exception that
    carries it, so the *same* fault was survivable on two paths and fatal on the one where giving up
    costs a peer their reply. Recovering here answers them **now**; the two-phase claim answers them
    ~12 minutes and a second step budget later.
    """
    provider = TransportFailingProvider(httpx.ReadTimeout("The read operation timed out"))
    delays, spy = _no_sleep()

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        reply = Engine(provider, ToolRegistry(), sleep=spy).run([Message.user("hi")])

    assert reply.content == "the real answer"
    assert provider.calls == 2  # failed once, retried, succeeded
    # The 0.5s server-hiccup beat, not the rate limit's patient schedule: this call already waited
    # out the whole client timeout, so what it needs next is a re-route rather than more waiting.
    assert delays == [0.5]
    line = next(r.getMessage() for r in caplog.records if is_retry(r.getMessage()))
    assert "reason=timeout" in line, line


def test_a_bare_connect_failure_is_retried_and_named_transport(caplog):
    """The half where nothing reached the model — the safest of all to re-issue, and the one whose
    word must stay distinct so a journal can tell a dead network from a slow vendor."""
    provider = TransportFailingProvider(httpx.ConnectError("[Errno 8] nodename nor servname"))
    delays, spy = _no_sleep()

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        assert Engine(provider, ToolRegistry(), sleep=spy).run([Message.user("hi")]).content

    assert provider.calls == 2
    assert delays == [0.5]
    line = next(r.getMessage() for r in caplog.records if is_retry(r.getMessage()))
    assert "reason=transport" in line, line


def test_a_timeout_an_sdk_wrapped_reads_the_same_word_as_a_bare_one(caplog):
    """A depth-1 read would answer correctly on one adapter and wrongly on the other.

    The `openrouter` adapter chains the raw transport failure; the `openai` adapter chains its SDK's
    own wrapper around one. Reading only `__cause__` would call the second a ``transport`` fault —
    the same decided-by-nobody asymmetry between adapters that this whole fix exists to remove,
    reappearing in the fix for it.

    This pins the *walk*, with a non-timeout wrapper so only the depth is under test. The **real**
    chain each SDK produces is pinned against the SDK itself in `tests/test_provider.py`, because a
    double that chains the exception this module expects proves nothing about what the vendor sends.
    """
    wrapper = RuntimeError("the SDK's own wrapper, which names no timeout")
    wrapper.__cause__ = httpx.ReadTimeout("The read operation timed out")
    provider = TransportFailingProvider(wrapper)
    _, spy = _no_sleep()

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        assert Engine(provider, ToolRegistry(), sleep=spy).run([Message.user("hi")]).content

    line = next(r.getMessage() for r in caplog.records if is_retry(r.getMessage()))
    assert "reason=timeout" in line, line


def test_a_transport_that_never_clears_is_still_bounded():
    """A genuinely-unreachable provider must not be retried forever: the wake still aborts, with the
    transport error, after exactly `response_retries` extra attempts."""
    provider = TransportFailingProvider(httpx.ConnectError("connection refused"), fails=99)
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=2, sleep=spy)

    with pytest.raises(ProviderConnectionError):
        engine.run([Message.user("hi")])

    assert provider.calls == 3  # response_retries + 1
    assert delays == [0.5, 1.0]


def test_a_timeout_that_never_clears_is_retried_once_and_no_more():
    """Issue #589's second defect, closed: a timeout is never re-sent into the same wall twice.

    The engine used to spend every one of its `response_retries` on a read timeout — the identical
    request with the identical budget, 0.5 s and 1 s after it failed — which on 2026-09-29 burned
    three minutes per step for @glm-5.2 and then failed the wake anyway. A timeout now earns one
    retry, at a larger budget, whatever `response_retries` allows; a second timeout gives up.
    """
    provider = TransportFailingProvider(httpx.ReadTimeout("gone"), fails=99)
    delays, spy = _no_sleep()
    engine = Engine(provider, ToolRegistry(), response_retries=5, sleep=spy)

    with pytest.raises(ProviderConnectionError):
        engine.run([Message.user("hi")])

    assert provider.calls == 2  # the attempt and its one retry, not response_retries + 1
    assert delays == [0.5]


def test_the_give_up_line_names_a_timeout_apart_from_a_transport_drop(caplog):
    """The two send an operator to different places, so the final ERROR must not blur them into the
    unparseable-response reason every non-429, non-5xx fault used to land in."""
    _, spy = _no_sleep()

    with caplog.at_level(logging.ERROR, logger="basecradle_harness"):
        with pytest.raises(ProviderConnectionError):
            Engine(
                TransportFailingProvider(httpx.ReadTimeout("gone"), fails=99),
                ToolRegistry(),
                response_retries=0,
                sleep=spy,
            ).run([Message.user("hi")])
        with pytest.raises(ProviderConnectionError):
            Engine(
                TransportFailingProvider(httpx.ConnectError("gone"), fails=99),
                ToolRegistry(),
                response_retries=0,
                sleep=spy,
            ).run([Message.user("hi")])

    errors = [plain(r.getMessage()) for r in caplog.records if r.levelname == "ERROR"]
    assert [m.split(" reason=", 1)[1].split(" ", 1)[0] for m in errors] == ["timeout", "transport"]
    assert all(" outcome=failed attempt=1/1 " in m for m in errors), errors


def test_response_retries_zero_still_disables_the_transport_retry():
    """The one knob on this axis governs the new class exactly as it governs the other three."""
    provider = TransportFailingProvider(httpx.ReadTimeout("gone"), fails=99)
    delays, spy = _no_sleep()

    with pytest.raises(ProviderConnectionError):
        Engine(provider, ToolRegistry(), response_retries=0, sleep=spy).run([Message.user("hi")])

    assert provider.calls == 1
    assert delays == []


# === The brain's final failure is its own `llm` line (issue #782) ================================


def test_a_fault_that_is_never_retried_ends_on_its_own_warning_line(caplog):
    """A permanent fault propagates on the first raise, as it always has, and now says so on the
    call's own line: `outcome=failed` at WARNING, with the step it happened at. WARNING, because
    the wake's own lines carry the verdict that pages; nothing new reaches ERROR."""
    provider = AuthFailingProvider()
    engine = Engine(provider, ToolRegistry(), response_retries=2, sleep=lambda _s: None)

    with (
        caplog.at_level(logging.DEBUG, logger="basecradle_harness"),
        pytest.raises(ProviderAuthError),
    ):
        engine.run([Message.user("hi")])

    assert provider.calls == 1  # never retried
    (line,) = [r for r in caplog.records if plain(r.getMessage()).startswith("llm end provider=")]
    text = plain(line.getMessage())
    assert line.levelno == logging.WARNING
    assert " purpose=main " in text and " outcome=failed attempt=1/3 reason=config:auth " in text
    assert " step=1/" in text and "tokens_in=" not in text and "cost=" not in text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_successful_call_after_a_retry_ends_ok_and_is_the_only_call(caplog):
    """One retry, then an answer: a `retrying` line and the adapter's own `ok` line, never a
    `failed` one — the give-up is written only when nothing will re-issue the call."""
    provider = FlakyProvider(fails=1, reply=Message.assistant(content="the real answer"))
    engine = Engine(provider, ToolRegistry(), sleep=lambda _s: None)

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        engine.run([Message.user("hi")])

    lines = [plain(r.getMessage()) for r in caplog.records]
    assert sum(1 for m in lines if is_retry(m)) == 1
    assert not any("outcome=failed" in m for m in lines)


def test_an_adapter_raising_outside_the_taxonomy_still_ends_on_a_failed_line(caplog):
    """A defect in an adapter is still a call that ended with no answer (issue #782 review)."""

    class _Broken:
        def chat(self, messages, tools=None):
            raise RuntimeError("adapter bug")

    engine = Engine(_Broken(), ToolRegistry(), sleep=lambda _s: None)
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"), pytest.raises(RuntimeError):
        engine.run([Message.user("hi")])

    (line,) = [
        plain(r.getMessage()) for r in caplog.records if "llm end provider=" in r.getMessage()
    ]
    assert " outcome=failed attempt=1/3 reason=provider_error " in line
