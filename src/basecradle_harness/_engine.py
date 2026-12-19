"""The agent loop: think → act → think → … → respond.

The engine is the nervous system, and it is deliberately ignorant of "safe". It
holds no policy of its own: it runs whatever tools its `ToolRegistry` contains,
and that registry is what a policy gated at registration time. Hand it a locked
registry and it runs the safe Harness default; hand it an unlocked one and the
very same loop runs the unlocked profile. That is the whole "one engine, two
Harness profiles" design, and it is why there is not a single profile-specific
assumption in this file.

One turn (`run`) is: ask the provider for the next message; if it is plain text,
the turn is over; if it carries tool calls, run each through the registry, append
the results, and ask again — until the model answers with no more calls or the
step budget is spent. A live step-counter note rides ahead of every provider call
so the model paces itself against the budget, and if the budget is spent with the
model still calling tools the engine makes one out-of-budget **reserve** call
(tools withheld) for a self-authored progress report rather than cutting off with
a canned string (issue #243).

That final text is **not** a reply to anyone (issue #293). Speaking is a tool call
like any other action; the text a turn ends on is the agent's *unspoken* narration —
written to its log (a flight recorder nobody watches), fed to its own memory, and shown
to its own next turn. The engine is as ignorant of that as it is of "safe": it returns
the message; `_wake` decides (and it decides to post nothing).

A tool may return more than text. When it returns a `ToolResult` carrying images
(the assets tool's `view` action does, so a peer can *see* a picture), the engine
appends the text as the `tool` result and then injects the images as a synthetic
`user` turn — because on every provider a function-tool *result* is text-only;
an image has to enter as model *input*. Once the model has answered, the engine
**evicts** those pixels (keeping a short text breadcrumb), so a viewed image is
not re-sent — and re-billed — on every later turn. Viewing is on-demand: cheap to
do again, never a standing cost.

A `ToolResult` may also carry **videos** (the assets `watch` action, issue #471), and the same
seam serves them at three tiers chosen from the provider's own declared
capabilities — never from a vendor name: a model that takes video gets the video,
a model that takes images gets sampled frames, a model that takes neither gets an
honest caption saying so. Whichever tier fires, the payload is evicted after the
turn exactly as pixels are.

And it may carry **audio** (the assets `listen` action on a model that hears, issue #1122), by the
same seam and the same eviction. There is one tier: a model that takes no audio is never handed any,
because its `listen` answers with a transcript.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from basecradle_harness import _arguments
from basecradle_harness._assets import model_sees_images, model_sees_video
from basecradle_harness._attempts import another_attempt_follows
from basecradle_harness._elision import archive_marker, refusal
from basecradle_harness._exceptions import (
    TRANSIENT_FAILURES,
    EngineError,
    ProviderAudioRefusedError,
    ProviderConnectionError,
    ProviderError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderServerError,
    ProviderTruncatedError,
)
from basecradle_harness._hearing import hearing
from basecradle_harness._messages import (
    AudioContent,
    ImageContent,
    Message,
    ToolResult,
    ToolSpec,
    VideoContent,
)
from basecradle_harness._observability import (
    HARNESS_EXECUTOR,
    MAIN,
    ToolMeter,
    ToolUse,
    _secs,
    at_step,
    describe_provider,
    kv,
    log_tool,
    tool_meter,
    tool_use,
    truncated,
)
from basecradle_harness._provider import Provider
from basecradle_harness._repeats import REASON as REPEATED_REFUSAL
from basecradle_harness._repeats import Repeats
from basecradle_harness._retry import Retry, _default_backoff, connection_reason, log_brain_failure
from basecradle_harness._secret import PublishRefused
from basecradle_harness._server_tools import bound as bound_server_tools
from basecradle_harness._server_tools import with_records
from basecradle_harness._timeouts import bind_scale, last_timeout
from basecradle_harness._tools import ToolRegistry

_log = logging.getLogger("basecradle_harness")

#: The ``reason=`` slugs this module's lines carry, and the wake's for the same facts
#: (`docs/telemetry.md` → Lines Only It Uses; issue #759): a reply the vendor stopped at the output
#: budget; a model that takes no image input; a clip whose frames would not decode — the describer's
#: word for that too.
OUTPUT_BUDGET = "output_budget"
NO_IMAGE_INPUT = "no_image_input"
UNDECODABLE_VIDEO = "undecodable_video"
#: Why a recording did not reach the model: it takes no audio, or its vendor refused this one.
NO_AUDIO_INPUT = "no_audio_input"
AUDIO_REFUSED = "refused"
OVER_REQUEST_LIMIT = "over_request_limit"

#: The most audio, in characters of data URL, one turn keeps in hearing. A bound on this machine's
#: memory, not a vendor's: every step re-sends what is held, and an uncompressed recording is large
#: for its length. It holds two three-minute CD-quality WAV renders side by side.
HELD_AUDIO_CHARS = 100 * 1024 * 1024

#: How many **extra** times the engine re-requests a provider call that failed *transiently* — an
#: unparseable body (`ProviderResponseError`, issue #259), the provider's own 5xx
#: (`ProviderServerError`, issue #284), or a routed upstream's 429 (`ProviderRateLimitError`, issue
#: #506) — before giving up. 2 → up to 3 total attempts. All three faults are momentary (the same
#: call re-issued usually succeeds), so a small bound recovers the common case while a wake that is
#: genuinely wedged still fails fast. 0 disables the retry (a single attempt). Per-agent override
#: rides `HARNESS_RESPONSE_RETRIES` (see `_response_retries_from_env`) — and it is the **only** knob
#: on this axis: the total-sleep budget beside it is a constant, because two env vars governing one
#: retry is one way to disagree with yourself.
DEFAULT_RESPONSE_RETRIES = 2

#: The provider faults worth trying again, and the *only* ones. All four mean "the request was
#: fine; something momentary went wrong" — a body that arrived mangled, a provider that fell over on
#: its own side, a router whose chosen upstream was momentarily at capacity, or a transport that
#: dropped or timed out. Everything else (auth, context overflow, a bad model_params key) is either
#: permanent or has its own handling, and re-issuing it would merely repeat it. Classified by the
#: **nature of the fault**, never the vendor: each adapter maps its own SDK's failures onto these
#: four, so one rule in one place governs every provider.
#:
#: **`ProviderConnectionError` joined in issue #545, and it is the same story as the 429 one
#: paragraph down — with the aggravation that the policy already said so.**
#: `_retry.RETRYABLE_REASONS` has listed ``timeout`` and ``transport`` since it shipped, and both
#: are what `_rerank._fault_of` and `_retry.fault_slug` emit for this class; the engine simply
#: never caught the exception that carries them, so the *same* fault was retried on the memory and
#: describe paths and fatal on the brain's. On 2026-09-20 @glm-5.2 lost a whole wake to
#: ``The read operation timed out`` with no retry line anywhere in it: ~12 minutes and a
#: second full step budget to recover what a ≤3s wait would have survived.
#:
#: **It was also the pre-#284 shape, in the class #284's own note names.** The `openai` SDK retried
#: `APITimeoutError` and `APIConnectionError` internally (the adapter left ``max_retries`` on)
#: while the `openrouter` adapter sets ``retry_config=None`` — so a read timeout was survivable
#: three times over on one provider and fatal on the first raise on another, decided by nobody. That
#: is the sentence below condemning the state this constant was in. (Since issue #589 no adapter
#: retries inside its SDK: this retry is the only one, on every provider.)
#:
#: **What the retry cannot do is double-act, and that is what makes it safe** (the objection is
#: answered in full in `basecradle_harness._retry`): a call that never returned dispatched no tools
#: and persisted nothing, so nothing on the platform and nothing in the transcript can happen twice.
#: A read timeout *can* buy a duplicate generation at the vendor — bounded by the attempt count, and
#: the exposure every `openai`-SDK agent has always taken.
#:
#: **A timeout is the one member retried differently, and issue #589 is why.** The first cut of
#: #545 re-sent a timed-out call as it was — into the identical wall, twice more: on 2026-09-29
#: @glm-5.2's ninth step needed more than the flat 60 s every call then got, and each step burned
#: three minutes failing identically. Timeouts are now *fitted* to the call
#: (`basecradle_harness._timeouts`), and a timeout earns **one** retry, at twice the budget
#: (`_retry.TIMEOUT_RETRIES`; `_chat` binds the larger budget on the adapter). The wall-clock cost of
#: a provider that accepts a request and never answers is therefore one fit plus twice the fit
#: before the wake fails — stated in `_timeouts`, and the shape the NOC's Wake Duration Outlier
#: alert watches.
#:
#: **The 429 joined in issue #506, reversing a deliberate exclusion, and the reversal is the
#: interesting part.** It was excluded on the reasoning that hammering a rate-limited endpoint only
#: deepens the hole — correct for an unbounded retry against a single server, and wrong for what the
#: fleet runs: OpenRouter **re-routes** on the re-issued request, so one pinned upstream's 429 says
#: nothing about the pool. The live evidence settled it on the *memory* path (four reranks lost to
#: 429s that cleared in about a second, one while a sibling agent's rerank succeeded on another
#: endpoint in the same second) and it is the same taxonomy line here, so the brain call takes it
#: too — zero brain-call 429s in the 30 days before, which makes this a class closed before it bit
#: rather than after. What keeps the old reasoning honest is the bound: the wait is capped and it is
#: **the vendor's own ``Retry-After`` where one was given** (`basecradle_harness._retry`).
#:
#: **What is uniform here is the policy *and* the attempt count, and the second half is new.** Until
#: issue #589 the `openai` SDK carried ``max_retries=2`` and composed with this retry — a 5xx took up
#: to 3 × 3 = 9 HTTP attempts there against exactly 3 on the native adapters. That was defended here
#: as resilience the engine lacked, because the engine did not retry connection errors; #545 made it
#: retry them, and #589 found the composition's worst member: the SDK re-sent a **timed-out** request
#: with the identical budget, which is the wall this retry now refuses to walk into. So every adapter
#: leaves retrying to this one policy, and a fault takes the same attempts on every provider. (The
#: native xAI path kept `xai_sdk`'s gRPC retry policy until issue #966, which re-sent an `UNAVAILABLE`
#: the endpoint answered five times; `_xai_sdk.CHANNEL_OPTIONS` replaces it, and
#: `tests/test_sdk_retries.py` counts one request per attempt on every adapter.)
#:
#: **The bound worth knowing is wall-clock, not attempts.** A 5xx normally returns *fast*, so its
#: attempts cost ~1.5s of backoff and are irrelevant. The pathological shape is a **slow** 5xx — a
#: gateway that burns the whole generation budget before answering — which is a genuinely-down
#: provider, and the wake fails either way, slowly. The *sleep* half has the total-time deadline
#: (`_retry.RETRY_BUDGET_SECONDS`, issue #506); the per-attempt budget is the fitted one
#: (`basecradle_harness._timeouts`).
#:
#: **The tuple itself lives in `_exceptions`** (issue #951), because a fault that outlasts this retry
#: is what a wake then gives up on as an outage: one definition, read at both distances.
_TRANSIENT = TRANSIENT_FAILURES

#: The backoff before a transient retry, in seconds, scaled by attempt number (0.5s, then 1.0s, …).
#: Deliberately sub-second-to-low: these are momentary server hiccups, so the retry should add a
#: beat, not the SDK's old up-to-an-hour backoff (which would hang the wake).
#:
#: It applies to the two faults it was written for and **not** to a 429, which takes the shared
#: schedule instead (`_backoff`): a server hiccup is over in a blink, while a rate limit is a
#: capacity window that a half-second does not outlast.
_RETRY_BACKOFF_BASE = 0.5

#: A transient fault → the ``reason=`` word the shared retry line carries. Spelled as the same
#: vocabulary `_rerank._fault_of` and `_retry.fault_slug` emit, so one grep reads every retry on
#: the box whatever purpose made the call, and so `_retry.RETRYABLE_REASONS` gates all three the
#: same way. Ordered most-specific first, because these classes subclass one another.
#:
#: `ProviderConnectionError` is deliberately **not** in this table: its word is not fixed by its
#: class (``timeout`` or ``transport``, read off the cause), so it is answered by the one shared
#: `_retry.connection_reason` that every call site reads — see `_reason`.
_REASONS: tuple[tuple[type[Exception], str], ...] = (
    (ProviderRateLimitError, "rate_limited"),
    (ProviderServerError, "server_error"),
    (ProviderTruncatedError, "truncated"),
    (ProviderResponseError, "invalid_response"),
)


def _reason(exc: object) -> str:
    """The retry vocabulary's word for a transient fault (`_REASONS`)."""
    if isinstance(exc, ProviderConnectionError):
        # The one class a lookup table cannot answer: the adapters collapse every transport failure
        # into it, so *we waited* versus *we never got there* has to be read off the cause. Shared,
        # never spelled here, so a read timeout reads the same in a brain line, a rerank line and a
        # describe line (issue #545).
        return connection_reason(exc)
    for kind, reason in _REASONS:
        if isinstance(exc, kind):
            return reason
    return "provider_error"


def _backoff(attempt: int, reason: str) -> float:
    """The wait before the engine's nth retry, by fault class.

    A 429 takes the shared schedule (1s, 2s) and, ahead of it, whatever ``Retry-After`` the vendor
    stated; a 5xx, an unparseable body, or a transport fault keeps the 0.5s/1s beat this file has
    always used. Both draw on the one total-sleep budget, so the engine's own *wall-clock* exposure
    to a retry loop is bounded — the fix this file's own `_TRANSIENT` note said was the right one if
    the pathological slow-5xx case ever bit. At the shipped `DEFAULT_RESPONSE_RETRIES` the budget
    never binds on the 5xx path (0.5 + 1.0 = 1.5s); it binds only where an operator raised
    ``HARNESS_RESPONSE_RETRIES`` far enough to want bounding.

    **A timeout stays on the short beat on purpose, and it is worth saying why the long one looks
    right**: a rate limit is a *capacity window* that a half-second does not outlast, so it earns
    the patient schedule — but a call that timed out has already waited its whole fitted budget, and
    what it needs next is *more room for the answer*, which is what its one retry gets (twice the
    budget, issue #589). Sleeping longer between the two would buy nothing.
    """
    return (
        _default_backoff(attempt, reason)
        if reason == "rate_limited"
        else _RETRY_BACKOFF_BASE * attempt
    )


#: The per-turn provider-call budget. A deliberate research-lab over-provision: an agent's
#: self-scheduled task legitimately fans out into several sub-actions (read the timeline, check
#: mail, research, upload an asset, reply), which 8 calls could not fit — the cap @glm-5.2 hit
#: twice on 2026-07-04 (issue #243). Tune down later from the `wake used X/N steps` log data.
#: Per-agent override rides `HARNESS_MAX_STEPS` (see `_max_steps_from_env`).
DEFAULT_MAX_STEPS = 24

#: How every step-counter note opens, and the fixed part of its counter line (`_step_note`) —
#: together, how one is recognized in a transcript (`is_step_note`). Constants rather than literals
#: in two places for the reason `_context._SUMMARY_MARKER` is: a marker whose writer and reader
#: spell it separately drifts the first time the wording is edited, silently, with nothing failing.
_STEP_NOTE_HEADER = "Current Time: "
_STEP_NOTE_MARKER = "\n\nStep "

#: The trailing marker a turn gets when the model's **final text** was cut off mid-answer because
#: the output budget ran out (issue #490). It does two jobs, and they are the same job seen from
#: two sides:
#:
#: - **It unfinishes the turn.** `_wake._turn_narration` reads a turn's commit record as *the work
#:   ends on an assistant turn with text and no tool calls*; a trailing `system` note is exactly
#:   what a turn that failed already leaves (`_session._failure_note`), so the classifier sees a
#:   turn still owing work rather than a model that finished and chose what to say.
#: - **It is what the resumed turn reads.** A resume replays the transcript up to the interruption,
#:   so this sentence is the model's own account of what happened to it — which is why it names the
#:   budget rather than blaming the model, and why it says what finishing looks like.
#:
#: A constant rather than a literal in two places, for the reason `_STEP_NOTE_MARKER` is one.
_TRUNCATED_NOTE = (
    "[the text above was cut off: this turn's output budget ran out mid-answer. Nothing that "
    "already ran was lost, and nothing has been repeated — the turn is simply unfinished. "
    "Finish it: continue from where that text stops, and end on plain text.]"
)

#: Below this many steps *remaining* (counting the current one), the live counter switches from
#: the terse "Step N of M." to strategic guidance — prioritize, summarize, self-schedule a
#: continuation, and end with a text reply. Small so the escalation is only the final stretch.
_ESCALATION_THRESHOLD = 5

#: The nudge that rides the one out-of-budget **reserve** call (tools withheld) when the model is
#: still calling tools at step N. It asks for an honest, self-authored progress report — the
#: primary path that replaces the old canned "I got stuck" string (issue #243).
#:
#: It names the `messages` tool (issue #295) for the same reason the mention nudge does: a model
#: that does not connect "a tool" to *which* tool learns nothing from being told its last text is
#: unspoken. Past tense on purpose — the reserve call withholds tools, so this is the epitaph of a
#: missed post, not an instruction to make one now.
_RESERVE_NUDGE = (
    "You've reached the step limit for this turn. Write an honest progress report: what you "
    "completed, what remains, and what the next turn should do. This is your last text of the "
    "turn and it is unspoken — it goes to your log and your memory, not to any timeline — so if "
    "a peer is waiting on something, that had to be posted with the `messages` tool. Wrap up in "
    "plain text."
)

#: A post-turn hook: given the assistant turn the provider just produced and the live
#: transcript, it may append follow-up turns and returns whether the loop must continue even
#: when the turn carried no tool calls. The engine stays ignorant of *why* — the collaborators
#: that know are injected, like the provider and tools. Two ship: the code-execution Asset bridge
#: (harvest the run's output files into Assets, then feed their uuids back so the model can cite
#: them) and the no-reply informer (`_unspoken.NoReplyInformer`: the agent's turn is ending with
#: nothing done when the message called for a reply — say why, or act). Compose with `compose_hooks`.
TurnHook = Callable[[Message, "list[Message]"], bool]


def compose_hooks(first: TurnHook | None, second: TurnHook | None) -> TurnHook | None:
    """Chain two `TurnHook`s into one, **order-sensitively** — first, then second.

    Both shipped hooks want the same moment (the turn is ending), so they have to share it, and the
    order is load-bearing rather than cosmetic: `first` runs, and if it asks the loop to continue,
    `second` is not consulted at all. The turn is *not* ending — it was extended — and a hook that
    fires on a turn still in flight fires on a false premise. Concretely: the code-execution bridge
    harvests output files and feeds their uuids back, so the model can still act; the mention
    informer must not conclude "ending with nothing done" in the middle of that.

    ``None`` on either side collapses to the other (and to ``None`` when both are absent), so a
    caller composes unconditionally without special-casing the common no-hook build.
    """
    if first is None:
        return second
    if second is None:
        return first

    def chained(reply: Message, messages: list[Message]) -> bool:
        if first(reply, messages):
            return True  # the turn was extended: it is not ending, so `second` has no premise yet
        return bool(second(reply, messages))

    return chained


class Engine:
    """Runs the think→act loop for one provider against one tool registry.

    Args:
        provider: The model. Only its `chat` method is used.
        tools: The registry whose tools the model may call. Its policy has
            already gated what could be registered; the engine just runs them.
        max_steps: The most provider calls one `run` may make before the reserve
            summary fires (see `run`). Bounds runaway tool loops.
        turn_hook: An optional post-turn callback (see `TurnHook`). ``None`` (the
            default) is byte-identical to the loop without it. It bounds itself the
            same way tool calls do — `max_steps` caps the whole loop regardless of
            what the hook requests, so a misbehaving hook cannot run away.
        server_builtins: The active **server-side** built-in names (e.g. ``web_search``)
            the provider runs itself, never dispatched through the local registry. Used
            only to answer a model that mistakenly *calls one as a function* with targeted
            guidance instead of the generic "no tool named X" error (issue #245); the
            generic error still stands for a genuinely unknown name. Empty by default.
        withheld_tools: ``name → refusal`` for tools deliberately **not** offered to the model
            (issue #553 — an MCP tool withheld by a documented, dated exception). A model that
            calls one anyway gets that refusal — what the tool is, why it is withheld, who
            decided, what to use instead — rather than "no tool named X", which reads as a tool
            that broke and invites a retry. Never consulted for a tool that *is* registered.
            Empty by default.
        response_retries: How many extra times a provider call that failed **transiently** is
            re-requested before the failure propagates — an unparseable response
            (`ProviderResponseError`, the truncated/EOF-mid-JSON class, issue #259) or the
            provider's own 5xx (`ProviderServerError`, issue #284). Defaults to
            `DEFAULT_RESPONSE_RETRIES`; 0 disables the retry. Only the transient classes are
            retried (`_TRANSIENT`) — an auth or permanent error is never re-tried
            here, because re-issuing it would only repeat it.
        clock: Injectable source of the current UTC time, used to stamp each step-counter
            note and to measure per-step elapsed time. Defaults to the wall clock; a test
            drives it to assert the counter and timing deterministically.
        sleep: Injectable sleep used only for the response-retry backoff. Defaults to
            `time.sleep`; a test passes a no-op so the retry path runs without real delay.
    """

    def __init__(
        self,
        provider: Provider,
        tools: ToolRegistry,
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        turn_hook: TurnHook | None = None,
        server_builtins: Sequence[str] = (),
        withheld_tools: Mapping[str, str] | None = None,
        response_retries: int = DEFAULT_RESPONSE_RETRIES,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.provider = provider
        self.tools = tools
        self.max_steps = max_steps
        #: The hook this engine was *built* with, kept alongside the live one so a hosting agent
        #: can compose onto it **idempotently**. A `WakeAgent`/`TimelineAgent` attaches its mention
        #: informer by composing (`compose_hooks(engine.base_turn_hook, …)`) rather than by chaining
        #: onto whatever is already there — because chaining accretes: two agents built over one
        #: `Harness` would stack two informers, each holding the *other's* dead `SpeechLedger`, and
        #: a stale-armed one would then nudge on a turn it knows nothing about.
        self.base_turn_hook = turn_hook
        self.turn_hook = turn_hook
        self.server_builtins = frozenset(server_builtins)
        self.withheld_tools = dict(withheld_tools or {})
        self.response_retries = response_retries
        #: Whether the **last** `run` ended in the out-of-budget reserve call rather than the model
        #: settling on its own (`_reserve_summary`). Read by the wake to label that turn's unspoken
        #: text `kind=reserve` — a step-capped turn and an ordinary one read very differently to
        #: anyone reconstructing a failure, and the journal is where they will look.
        self.reserve_used = False
        #: Whether the **last** `run` ended on a final text the vendor cut off at its output budget
        #: (issue #490). Set in the one place the marker is appended, so the live verdict and the
        #: transcript the recovery reads can never disagree about the same turn. The wake reads it
        #: to leave the driving item **pending** instead of committing it — a fragment is not the
        #: turn's terminal narration, and terminal narration is the commit record.
        self.output_truncated = False
        #: Whether the run in progress is a **resume** of an interrupted turn (`Session.resume`). A
        #: resume that runs out of the harness's own fitted budget is the turn's fault, never an
        #: outage (`_wake._turn_timed_out`, issue #589), so its wake does not exit ``75`` and no
        #: attempt follows its give-up, which therefore keeps its ERROR (issue #957).
        self.resuming = False
        #: The blind-model describer (issue #472), built lazily on first need and memoized for the
        #: life of this engine — one adapter instance per wake, never one per picture. ``False`` is
        #: *not yet asked*; ``None`` is *asked and there is none*, which is the ordinary case (no
        #: `HARNESS_DESCRIBER_MODEL`). The two are distinguished so a describer-less agent pays the
        #: env read once rather than on every withheld image. The describer also remembers what it
        #: said about each piece of media (issue #664), so one instance per wake is also one paid
        #: describe per picture, however many paths perceive it.
        self._describer: Any = False
        #: Each recorded turn's server-tool note as first shown, by turn identity, for this engine's
        #: life — one wake (`_server_tools.with_records`, issue #737).
        self._record_notes: dict[int, tuple[Message, str]] = {}
        #: Steps spent across every `run` this engine has driven, and how many runs that was. A
        #: wake process runs one engine, so together these *are* the wake's model usage — what its
        #: end-of-wake log line reports. `max_steps` is a **per-run** budget, so `steps_used` may
        #: exceed it across a multi-item wake (one run per activated task / posted asset / webhook
        #: delivery); `turns_run` is what says so, and is why the end line carries both. The
        #: out-of-budget reserve call is deliberately not counted as a step: it is the harness's
        #: call, never a step the model was promised.
        self.steps_used = 0
        self.turns_run = 0
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep or time.sleep

    def run(
        self, messages: list[Message], *, on_progress: Callable[[], None] | None = None
    ) -> Message:
        """Drive the conversation to a final text reply.

        Appends each assistant turn and every tool result onto `messages` (so the
        list is the full transcript afterward) and returns the final assistant
        message.

        `on_progress` is called each time the loop appends something a crash must not lose —
        and **the moment it is called is the contract**, not a detail (issue #297). It fires
        immediately after the assistant turn is appended and therefore **before a single one of
        that turn's tool calls is dispatched**, so a caller that persists here can rely on the
        one property the whole delivery guarantee rests on:

        > a tool call absent from the transcript is a tool call that never ran.

        Reverse the two and the guarantee inverts — a wake killed between the dispatch and the
        write leaves a message posted with no record that it was, and the recovery re-drives it
        into a second post. It fires again after every tool result (so a killed turn keeps the
        work it finished), after an injected image turn, and after the reserve summary. `None`
        (the default — the library and poll paths) is byte-identical to the loop without it.

        Before each provider call a terse **step-counter note** is appended (a
        trailing system turn: `Current Time: … / Step N of M.`), so the model always
        knows where it is in the budget; the note escalates to strategic guidance in
        the final stretch. The notes stay in the persisted transcript as an auditable
        step ledger (they are tiny and never evicted). Each step also emits one INFO
        log line (step number, the tools it called or `final reply`, elapsed) so a
        capped wake leaves a journald trace even if the transcript is lost.

        If the model is still calling tools when the budget is spent, the loop does
        **not** raise: it makes one out-of-budget **reserve** call with tools withheld
        (see `_reserve_summary`), asking the model to write its own honest progress
        report, and returns that. `EngineError` is now only the fallback-of-fallback —
        the reserve call itself failing.

        **A final text the vendor cut off is not the end of the turn** (issue #490). The loop still
        returns it — the fragment is real, and the wake journals it — but the turn is marked
        *unfinished*, in the transcript and in `output_truncated`, so the wake leaves its item
        pending and the recovery finishes the turn on the next wake (`_note_truncation`). The
        reserve summary is deliberately **not** covered by that: a step-capped turn is already at
        the end of the budget it was promised, so continuing it is the one thing that must not
        happen, and `reserve_used` is what says the turn ended that way.
        """
        specs = self.tools.specs() or None
        self.turns_run += 1
        self.reserve_used = False  # this run's verdict, until the budget says otherwise
        self.output_truncated = False  # ditto, until a vendor says it stopped for want of room
        shown: list[Message] = []  # image turns injected this run, evicted before returning
        repeats = Repeats()  # this turn's streak of one refused call, repeated (issue #1038)
        # The eviction must happen however the loop ends — including the reserve/error
        # path — or a viewed image's base64 lingers in the (mutated-in-place) transcript
        # and is re-sent on every later turn, the cost this exists to avoid.
        try:
            for step in range(1, self.max_steps + 1):
                # Every model call this step makes (the brain's, a describe inside a tool) names
                # the step on its `llm end` line, so a wake that died at step 5 of 24 says so (#782).
                with at_step(step, self.max_steps):
                    started = self._clock()
                    self.steps_used += 1
                    # Recency beats primacy for a changing value, and a stable prefix keeps the
                    # provider's prompt cache hot — so the counter rides a *trailing* system turn,
                    # re-appended each step, never a mutation of the head of the context.
                    messages.append(Message.system(_step_note(step, self.max_steps, started)))
                    reply = _unique_call_ids(self._ask(messages, specs))
                    # Read **here**, beside the call it describes, never at the return check below: the
                    # adapter's `last_finish_reason` is a *most recent call* field, and between this
                    # line and that check sits arbitrary work (tool dispatch, a turn hook) that a later
                    # change could give a model call of its own. Bound to its own reply, it stays right
                    # whatever grows in between.
                    stopped = getattr(self.provider, "last_finish_reason", None)
                    cut_off = stopped if truncated(stopped) else None
                    messages.append(reply)
                    # **Before the first dispatch, never after — and this one is allowed to fail the
                    # turn.** It is the write that turns "the model asked for these tools" into a
                    # durable fact, and every conclusion the recovery draws from an *absent* tool call
                    # rests on it landing first (issue #297). So it is the one progress call that is
                    # not swallowed: if it cannot be written, no tool may run. Nothing has posted yet,
                    # so the turn dies owing nobody anything, and the next wake picks the message up
                    # with the evidence intact. Swallowing it here would dispatch the tools with no
                    # record that they exist, which is precisely the bug — reached silently, on the
                    # near-full box where it is most likely.
                    if on_progress is not None:
                        on_progress()
                    pictures: list[ImageContent] = []
                    clips: list[VideoContent] = []
                    recordings: list[AudioContent] = []
                    for call in reply.tool_calls:
                        result = self._run_tool(call.name, call.arguments, repeats=repeats)
                        text, images, videos, audios = _split_result(result)
                        messages.append(Message.tool(tool_call_id=call.id, content=text))
                        _progress(on_progress)
                        pictures.extend(images)
                        clips.extend(videos)
                        recordings.extend(audios)
                    if pictures or clips or recordings:
                        self._show_media(pictures, clips, recordings, messages, shown)
                        _progress(on_progress)
                    # A post-turn hook may append follow-up turns (e.g. the code-exec bridge
                    # storing output files as Assets and feeding their uuids back) and ask the loop
                    # to continue so the model can use them. It runs *after* any tool results, so a
                    # follow-up turn lands cleanly at the end of the transcript, and it bounds itself:
                    # `max_steps` still caps the whole loop, and the bridge dedups its harvest, so a
                    # settled run surfaces nothing new and the hook returns False on the next pass.
                    extend = bool(self.turn_hook(reply, messages)) if self.turn_hook else False
                    if extend:
                        # The hook appended turns of its own — and the code-execution bridge does more
                        # than append: it *creates Assets on the timeline* before it does. Persist, so
                        # what it did is on the record before the next provider call can be killed
                        # mid-flight (issue #297).
                        _progress(on_progress)
                    self._log_step(step, reply, extend, started)
                    ending = not reply.tool_calls and not extend
                    if cut_off:
                        # **Logged wherever it happens; marked only where it ends the turn.** A reply
                        # cut off *mid*-turn is not the commit record — the loop runs its tools, or a
                        # hook extends it, and some later reply is what settles the turn — so marking
                        # it would stamp a turn that is still working. But it is still the model
                        # running out of room, which is exactly the thing nothing could see before
                        # issue #490, and the shape is common: a hook extends on precisely the
                        # "no tool calls, no text" ending a truncated narration produces.
                        self._note_truncation(messages, on_progress, step, cut_off, ending=ending)
                    if ending:
                        # The step-usage line is emitted either way: a turn that was cut off still
                        # spent the steps it spent, and a hole in that accounting is a hole in the
                        # wake's own record of what it cost.
                        _log.info("wake used %d/%d steps", step, self.max_steps)
                        return reply
            # Budget spent with the model still working: the reserve summary is the harness's,
            # never a step the model was promised — it is not counted or announced as one.
            #
            # WARNING, not INFO: spending the whole budget without settling *is* the step-cap
            # degradation. The turn still produces a good reply (the model's own progress report),
            # so nothing downstream looks wrong — which is exactly why the cap event has to be
            # findable by a severity filter rather than buried in the INFO stream.
            _log.warning("wake used %d/%d steps + reserve summary", self.max_steps, self.max_steps)
            self.reserve_used = True
            return self._reserve_summary(messages, on_progress)
        finally:
            _evict_images(shown)

    def _show_media(
        self,
        pictures: list[ImageContent],
        clips: list[VideoContent],
        recordings: list[AudioContent],
        messages: list[Message],
        shown: list[Message],
    ) -> None:
        """Place a turn's returned media as model input, at whatever tier the model can take.

        The clips are routed first (each one to video, frames, or a caption), then the pictures,
        so a turn that returned both ends with **one** injected turn per medium and never a `user`
        turn spliced between two tool results — the 400 that shape produces is the reason images
        were moved out of the per-call loop in the first place.
        """
        for clip in clips:
            self._show_video(clip, messages, shown)
        for recording in recordings:
            self._show_audio(recording, messages, shown)
        if pictures:
            self._show_images(pictures, messages, shown)

    def _show_video(
        self, clip: VideoContent, messages: list[Message], shown: list[Message]
    ) -> None:
        """Show one clip at the best tier the model supports — video, frames, or an honest note.

        The three tiers are read from the **provider's own declared capabilities**, never from a
        vendor branch (issue #471), and the order is a strict fallback:

        1. `model_sees_video` → the video itself, as a `videos`-bearing injected turn, **cut to the
           `start`/`end` window the agent asked for** (`_video.native_watch`, issue #482). That gate
           **fails closed** (`_assets.model_sees_video`): only a definite yes sends a video part,
           because sending one to a model without video input is a hard 400 that fails the whole
           wake, while guessing low merely costs a tier that still works.
        2. `model_sees_images` → frames decoded here and injected as images, honoring the
           `every`/`start`/`end` the agent asked for.
        3. Neither → the withheld caption, and the same WARNING an image gets. The clip's metadata
           already rode the tool result, so the note only has to say what was not shown and why.

        A **sampling failure** (a corrupt file, a decoder that cannot read the container) is not a
        crash and not a silent nothing: it degrades to a caption naming the reason, with a WARNING,
        so a wake survives a bad file the way it survives a failed image fetch. A **trim failure**
        degrades the same way, one notch quieter: the whole clip goes, and the caption says the
        window was not applied.
        """
        if model_sees_video(self.provider):
            watched = _native_watch(clip)
            turn = Message(
                role="user",
                content=_video_caption(watched),
                videos=[watched.clip],
                injected=True,
            )
            messages.append(turn)
            shown.append(turn)  # a payload-bearing turn is evicted after the reply
            return
        if model_sees_images(self.provider):
            try:
                caption, frames = _frames_of(clip)
            except ValueError as exc:
                self._log_video_withheld(
                    clip, UNDECODABLE_VIDEO, detail=f"could not sample frames: {exc}"
                )
                messages.append(
                    Message(role="user", content=_unsampled_caption(clip, exc), injected=True)
                )
                return
            turn = Message(role="user", content=caption, images=frames, injected=True)
            messages.append(turn)
            shown.append(turn)
            return
        described = self._describe(_media_name(clip), lambda d: d.describe_video(clip), video=True)
        if described is not None:
            messages.append(Message(role="user", content=described, injected=True))
            return
        self._log_video_withheld(clip, NO_IMAGE_INPUT)
        messages.append(Message(role="user", content=_withheld_caption([clip]), injected=True))

    def _show_audio(
        self, recording: AudioContent, messages: list[Message], shown: list[Message]
    ) -> None:
        """Play one recording to a model that hears, and keep what is in hearing within its limit.

        Fail-closed (`_hearing.hearing`): the tool hands back audio only where the adapter declares
        it, so a recording that reaches any other model is a wiring fault. It is withheld and said,
        never sent, because an audio part a model does not take is a 400 that fails the wake.

        A render, listen, revise loop plays one recording after another inside **one** turn, and the
        vendor bounds the audio of a whole request. So the newest stays and the oldest leaves first,
        its caption saying so, which is what keeps a long session of listening from ending in a
        refusal. `HELD_AUDIO_CHARS` bounds the same thing for this machine's memory.
        """
        limits = hearing(self.provider)
        if limits is None:
            self._log_audio_withheld(recording, NO_AUDIO_INPUT)
            content = f"(No audio input on this model — {_sound_name(recording)} was not played.)"
            messages.append(Message(role="user", content=content, injected=True))
            return
        turn = Message(
            role="user",
            content=f"(Playing audio: {_sound_name(recording)})",
            audios=[recording],
            injected=True,
        )
        messages.append(turn)
        shown.append(turn)
        held = [m for m in shown if m.audios]
        while len(held) > 1 and (
            sum(a.seconds for m in held for a in m.audios) > limits.max_request_seconds
            or sum(len(a.url) for m in held for a in m.audios) > HELD_AUDIO_CHARS
        ):
            oldest = held.pop(0)
            if not oldest.audios[0].heard:  # several at once: no request ever carried this one
                self._log_audio_withheld(oldest.audios[0], OVER_REQUEST_LIMIT)
            oldest.content = _out_of_hearing(oldest.audios[0])
            oldest.audios = []

    def _ask(
        self,
        messages: list[Message],
        tools: Sequence[ToolSpec] | None,
        *,
        deferrable: bool = True,
    ) -> Message:
        """`_chat`, where a recording the vendor refuses costs that recording and not the wake.

        The refusal names no recording, so the suspects are the ones no answered request has carried.
        One is the culprit. Several leave together, each told that the vendor refused them as a group
        and to be listened to alone: blaming any one would be a guess the agent reads as a fact. The
        call is then made again. With no suspect (a request that only grew), the newest leaves.
        """
        while True:
            try:
                reply = self._chat(messages, tools, deferrable=deferrable)
            except ProviderAudioRefusedError as exc:
                playing = [m for m in messages if m.audios]
                if not playing:
                    raise
                suspects = [m for m in playing if not m.audios[0].heard] or playing[-1:]
                for turn in suspects:
                    recording = turn.audios[0]
                    self._log_audio_withheld(recording, AUDIO_REFUSED, detail=str(exc))
                    turn.content = _refused_sound(recording, exc, among=len(suspects))
                    turn.audios = []
            else:
                for turn in messages:
                    for recording in turn.audios:
                        recording.heard = True
                return reply

    def _log_audio_withheld(
        self, recording: AudioContent, reason: str, detail: str | None = None
    ) -> None:
        """The record that a recording did not reach the model: `_log_video_withheld`'s sibling."""
        _, model = describe_provider(self.provider)
        _log.warning(
            "listen audio withheld from the model %s",
            kv(audio=_sound_name(recording), model=model, reason=reason, detail=detail),
        )

    def _show_images(
        self, pictures: list[ImageContent], messages: list[Message], shown: list[Message]
    ) -> None:
        """Place a picture-returning tool's images as model input — or, for a model with no
        vision, an honest note in their place (issue #316).

        A function-tool result is text-only on every provider, so an image enters as model
        *input*: a synthetic `user` turn carrying it. It goes after **every** tool result of
        this turn, never between two of them — a provider requires an assistant turn's tool
        results to follow it uninterrupted, and a `user` turn spliced into the middle is a 400.
        (It used to be appended per call, so a picture-returning tool called alongside any other
        tool produced exactly that.)

        **The pixels are shown only to a model that can take one** — the `view` tool's half of
        #228's vision gate. The asset-wake already gates a *peer's posted* image this way
        (`model_sees_images`, #228); `view` is the other entry point for pixels and until now was
        ungated. That was latent under 0.74.0 (the Chat serializer dropped `message.images`, so
        the pixels never reached the wire) and became live under #313/0.75.0, which taught that
        serializer to *send* them: a text-only model that calls `view` would then have the pixels
        put on the wire — where the endpoint rejects them or silently drops them — and read a
        caption for a picture it never received. The gate is here, not in the tool, because only
        the engine sees both the provider and the tool's returned pixels; the tool (body) has no
        view of the model (brain). It **fails open** (`model_sees_images`): a model that reports
        vision, or one whose capability can't be read, is shown the image exactly as before, so
        the only behavior change is a model that *definitely* cannot see.

        `injected` says what the turn is on both branches: it wears the `user` role because that
        is the only role an image (or the note standing in for it) may ride, but it is part of
        *this* turn's work, not a new turn of the conversation, so the recovery classifier and the
        compactor must not read it as a boundary (issue #297).
        """
        if model_sees_images(self.provider):
            shown_turn = Message(
                role="user", content=_caption(pictures), images=pictures, injected=True
            )
            messages.append(shown_turn)
            shown.append(shown_turn)  # only a pixel-bearing turn needs eviction after the reply
            return
        # No vision. If a describer is configured (issue #472), a second, vision-capable model
        # reads the pixels and the brain gets its words — the agent *works* instead of merely being
        # honest. Whether or not that succeeds, no pixels are injected here, so the turn is not
        # added to `shown` (nothing to evict) and stays a permanent, bounded breadcrumb.
        described = self._describe(_image_names(pictures), lambda d: d.describe_images(pictures))
        if described is not None:
            messages.append(Message(role="user", content=described, injected=True))
            return
        # No describer, or it failed: withhold the pixels and say so plainly rather than leave the
        # model a caption that promises sight. The description already rode the tool result
        # (`_describe`), so the note only has to name what was not shown and why.
        self._log_images_withheld(pictures)
        messages.append(Message(role="user", content=_withheld_caption(pictures), injected=True))

    def describer(self) -> Any:
        """The configured describer, built once per engine — or ``None`` when none is configured.

        Lazy on **both** axes: the env is read only when a model actually goes blind on some media,
        and the adapter is constructed only then too. A describer-less agent (the shipped default)
        therefore pays exactly one dict lookup, ever, and no vendor SDK is touched.

        The import is local because the factory lives in `_basecradle`, which imports this module.
        """
        if self._describer is False:
            from basecradle_harness._describer import describer_from_env

            self._describer = describer_from_env()
        return self._describer

    def _describe(
        self, subject: str, ask: Callable[[Any], str | None], *, video: bool = False
    ) -> str | None:
        """Run `ask` against the describer and wrap its answer as the injected turn's text.

        ``None`` — no describer configured, or it could not answer — means the caller falls back to
        the honest withheld caption. The caption this returns always **names the describer model**,
        so the transcript never lets the brain (or anyone reading its memory later) believe it saw
        pixels it never received.

        `video` reaches `described_caption`, which says a *clip* was watched and described as a
        whole rather than a still described (issue #479). The medium is the caller's knowledge —
        this seam sees only a subject and a callable — so it is passed, never inferred from the
        subject's file extension.
        """
        describer = self.describer()
        if describer is None:
            return None
        described = ask(describer)
        if described is None:
            return None
        from basecradle_harness._describer import described_caption

        _, model = describe_provider(self.provider)
        # INFO, not WARNING: this is the feature *working*. The WARNING belongs to the degrade it
        # replaced, and emitting one here would make a healthy described agent look broken on every
        # picture — which is how a real warning stops being read.
        _log.info(
            "media described for a model with no vision %s",
            kv(subject=subject, describer=describer.model, model=model),
        )
        return described_caption(subject, describer.model, described, video=video)

    def _log_images_withheld(self, pictures: list[ImageContent]) -> None:
        """The loud, greppable record that a viewed image was withheld from a no-vision model (#316).

        The asset-wake's sibling of this line is `_wake._log_image_degrade` (#228); a silent degrade
        is a defect (#293's visibility law), so this is a WARNING too. The engine sees the image's
        filename (`alt`) and the model, not the asset uuid — coarser than the wake's line, but enough
        to see the swap happened and to whom.

        **The head is byte-frozen.** A log head is a public interface the moment anything greps it,
        and a fleet dashboard's query lives outside this repo where no test and no code search can
        see it — #414 repainted two heads and silently broke both clauses of a founder-paged alarm.
        So video got its own head (`_log_video_withheld`) rather than this one being generalized:
        the two are different events and a consumer of either should not have to care about the
        other's release.
        """
        names = _image_names(pictures)
        _, model = describe_provider(self.provider)
        _log.warning(
            "view image withheld from a model with no vision %s",
            kv(images=names, model=model, reason=NO_IMAGE_INPUT),
        )

    def _log_video_withheld(
        self, clip: VideoContent, reason: str, detail: str | None = None
    ) -> None:
        """The loud, greppable record that a watched clip did not reach the model (#471).

        `_log_images_withheld`'s video sibling, and a separate line rather than a shared one — see
        that method on why a head is frozen once written. `reason` distinguishes *cannot* (the model
        takes no image input at all) from *failed* (the clip would not decode), because those want
        different fixes: the first is a model choice, the second is a bad file.
        """
        _, model = describe_provider(self.provider)
        _log.warning(
            "watch video withheld from the model %s",
            kv(video=_media_name(clip), model=model, reason=reason, detail=detail),
        )

    def _chat(
        self,
        messages: list[Message],
        tools: Sequence[ToolSpec] | None,
        *,
        deferrable: bool = True,
    ) -> Message:
        """One provider call, retrying the **transient** faults (issues #259, #284, #506, #545).

        Four failures are transient — the same call, re-issued unchanged, usually succeeds — and
        all four are retried here, bounded by `response_retries`, a short backoff, and a total
        sleep budget:

        - **`ProviderResponseError`** — the provider *answered* but the SDK could not parse the body
          (the "EOF while parsing a value" class first seen on GLM-5.2/OpenRouter, issue #259).
        - **`ProviderServerError`** — the provider failed on its own side (HTTP 5xx). It is the
          provider saying *"my fault, not yours"*: nothing about the request will be improved by
          changing it (issue #284).
        - **`ProviderRateLimitError`** — the upstream a router chose was momentarily at capacity
          (issue #506). It was deliberately excluded until the live 429s on the memory path proved
          the exclusion wrong for a *routed* provider; see `_TRANSIENT` for the whole reversal, and
          `basecradle_harness._retry` for the bound that keeps the old reasoning honest.
        - **`ProviderConnectionError`** — the transport failed: DNS, TCP, TLS, a connect timeout, or
          (the shape that opened issue #545) a **read** timeout, where the request was accepted and
          the answer never came back. `_retry.RETRYABLE_REASONS` had named both its words since it
          shipped, so the reranker and the describer already retried it; only this ``except`` could
          not reach it, which made the same fault survivable on two paths and fatal on the one where
          giving up costs a peer their reply.

        **Why retrying matters more than it looks.** A wake that aborts risks **dropping the peer's
        message** — the worst failure class this platform has — while a bounded retry costs cents.
        This used to be the *only* thing standing between a transient blip and a message lost
        forever: a wake marked each item seen *before* calling the model, so an abort meant no
        reply and no later wake to retry it. Issue #285 closed that hole (`_wake.py`: a claim is
        two-phase, and a dead wake's messages are re-driven rather than dropped), so a retry
        exhaustion here is now *recoverable* rather than terminal.

        Retrying is still exactly right, and the reason is worth keeping: recovery answers the peer
        **one wake later**, whereas surviving the blip in-flight answers them **now**. Cheap
        insurance against a slow reply, on top of insurance against no reply at all.

        **All three are classified by the nature of the fault, never by vendor** — every adapter maps
        its own SDK's parse failure, its own 5xx and its own 429 onto these shared classes, so the
        policy is one rule in one place. That uniformity is the point: before it, whether a 5xx was retried was an
        accident of which SDK an agent ran (the ``openai`` SDK retries 5xx internally; the native
        ``openrouter`` adapter disables its SDK's retry, since that one backs off for up to an hour
        and would hang a wake) — the same fault, silently fatal on one provider and survivable on
        another, decided by nobody.

        Everything else propagates on the first raise: an auth error, a context-length overflow
        (the session compacts and retries *that* its own way), or a permanent `ProviderError` such
        as a bad `model_params.json` key. Retrying a permanent fault only repeats it.

        **A timeout is retried once, with twice the budget, and never again** (issue #589). The
        adapter fits every call's budget to the call (`basecradle_harness._timeouts`); the retry's
        larger one is bound on the adapter here before the attempt (`_timeouts.bind_scale`), and
        lowered again whatever happens, so the next step — and any compaction call after this
        turn — runs at the ordinary fit.

        On exhaustion the last error is re-raised (the wake aborts with a clean non-zero exit). Every
        retried attempt writes the shared ``outcome=retrying`` WARNING, so a brain retry, a rerank
        retry and a describe retry read identically in one journal (issue #506), and the call's end
        is its own ``llm end`` line, ``outcome=failed`` (issue #782): at ERROR for the transient give-up,
        naming the fault and the attempts, so a dropped wake stays diagnosable from the logs alone;
        at WARNING for a fault that is not retried, whose verdict is the wake's own line.

        **The transient give-up is a WARNING while the router is about to try again** (issue #957).
        A give-up that propagates out of the turn ends the wake on an outage, which exits ``75``; on
        an attempt another follows (`another_attempt_follows`) that is a deferral, not a failure,
        and the call is about to be made again. ``deferrable=False`` is for a call whose give-up is
        caught inside the engine and never reaches the wake (the reserve summary, `_reserve_summary`): its
        wake does not exit ``75``, no attempt follows it, and it keeps the ERROR whatever attempt
        this is. So does a resume's timeout on the harness's own budget (`resuming`): the wake
        counts it toward the turn's resume ceiling and exits ``0``, never ``75``.
        """
        attempts = max(1, self.response_retries + 1)
        provider, model = describe_provider(self.provider)
        retry = Retry(
            provider=provider,
            model=model,
            purpose=MAIN,
            attempts=attempts,
            backoff=_backoff,
            sleep=self._sleep,
        )
        last_exc: ProviderError | None = None
        # Server-side tool activity is shown beside the turn it happened in (issue #727): a system
        # note per recorded turn, spliced into the request only — never into `messages`, which is
        # the transcript. Composed once per call; every retry sends the same request. Each turn's
        # note is the one it was first shown with for the life of this engine (`_record_notes`), so
        # a record marked mid-wake never changes bytes already sent (issue #737).
        shown = with_records(messages, self._record_notes)
        began = time.monotonic()
        try:
            for _ in range(attempts):
                bind_scale(self.provider, retry.timeout_scale)
                try:
                    reply = self.provider.chat(shown, tools=tools)
                except _TRANSIENT as exc:
                    last_exc = exc
                    if not retry.again(
                        exc, reason=_reason(exc), timed_out_after=last_timeout(self.provider)
                    ):
                        break
                except ProviderError as exc:
                    # Not transient: it propagates on the first raise, as it always has, and the
                    # call's line says it ended there (issue #782). WARNING, because the verdict a
                    # human acts on is the wake's own line (a report, a compaction, `wake failed`).
                    # `again` counts the attempt and, for a fault outside the retry gate, says no.
                    retry.again(exc, reason=_reason(exc))
                    log_brain_failure(
                        self.provider,
                        exc,
                        attempt=retry.label,
                        seconds=time.monotonic() - began,
                    )
                    raise
                except Exception as exc:
                    # An adapter raised outside the taxonomy (a defect in it, by definition). The
                    # call still ended with no answer, so it still says so, as `provider_error`.
                    retry.again(exc, reason="provider_error")
                    log_brain_failure(
                        self.provider,
                        exc,
                        attempt=retry.label,
                        seconds=time.monotonic() - began,
                    )
                    raise
                else:
                    # Bounded where every reply arrives, so the turn the model reads on the next
                    # step and the turn the disk keeps are the same record (`_server_tools.bound`).
                    # Outside the `try`: a fault here is the harness's, never the model call's.
                    reply.server_tools = bound_server_tools(reply.server_tools)
                    return reply
        finally:
            if retry.timeout_scale != 1.0:
                bind_scale(self.provider, 1.0)
        assert last_exc is not None  # the loop only exits here after catching at least once
        # A timeout names the budget it ran out of, so "the answer needed more than N seconds" is
        # read off the journal. Any other fault's budget says nothing about it and is left off —
        # and so does a vendor's own deadline (a gateway's 504), which was not the harness's (#759).
        timed_out = _reason(last_exc) == "timeout" and not getattr(
            last_exc, "vendor_deadline", False
        )
        budget = last_timeout(self.provider) if timed_out else None
        # Deferred, not failed, only when the give-up will end the wake on an outage another of
        # the router's attempts follows (issue #957): not a call the engine catches itself, and
        # not a resume's own-budget timeout, which the wake judges the turn's fault.
        deferred = deferrable and not (timed_out and self.resuming) and another_attempt_follows()
        # The give-up is the call's own `llm end` line, `outcome=failed` (issue #782), where it was a
        # prose ERROR: a fact the board needs never lives only in prose. It keeps the ERROR, so the
        # page it always raised is neither lost nor doubled.
        log_brain_failure(
            self.provider,
            last_exc,
            attempt=retry.label,
            seconds=time.monotonic() - began,
            level=logging.WARNING if deferred else logging.ERROR,
            extra={"timeout": None if budget is None else _secs(budget)},
        )
        raise last_exc

    def _log_step(self, step: int, reply: Message, extend: bool, started: datetime) -> None:
        """One INFO line per engine step — the journald ledger that survives a lost transcript.

        Names the step, what the model did (the tool(s) it called, or ``final reply`` when it
        settled), and the wall-clock elapsed for the whole step (provider call + its tool runs),
        so a step-capped wake is diagnosable from logs alone (issue #244).
        """
        elapsed = (self._clock() - started).total_seconds()
        _log.info(
            "step %d/%d: %s (%.2fs)", step, self.max_steps, _step_action(reply, extend), elapsed
        )

    def _note_truncation(
        self,
        messages: list[Message],
        on_progress: Callable[[], None] | None,
        step: int,
        stopped: str,
        *,
        ending: bool,
    ) -> None:
        """Record that a reply ran out of output budget — and, if it *ended* the turn, unfinish it.

        `Engine.run` returns on ``not reply.tool_calls and not extend`` — and a final text the
        vendor stopped at ``length`` is exactly that shape. The Delivery Guarantee reads a turn's
        terminal narration as its **commit record**: the turn finished, the claim settles, the mark
        advances, and no later wake ever looks at that message again. So a model cut off mid-thought
        was filed as a model that finished and chose what to say — silently, on every provider,
        because nothing read the finish reason the adapters had been reporting since issue #488.

        **The line is written whatever happened; the two writes below happen only when the turn is
        ending.** A truncated reply the loop is going to carry on from — its tools still to run, or
        a hook extending it — is not the commit record, and stamping it would mark a turn that is
        still working. It is still worth saying out loud: it is the model running out of room, and
        the extending case is not exotic, because both shipped hooks extend on exactly the "no tool
        calls" shape a truncated narration has. ``outcome=`` is what tells the two apart.

        When the turn *is* ending, two writes, and they are deliberately one act:

        - **the marker into the transcript**, so the *recovery* sees an unfinished turn. The
          classifier's whole vocabulary is the transcript, and it must reach the same verdict on the
          next wake — after this process is gone — as this one did in memory. The append is
          persisted immediately (`_progress`), because a marker that only ever lived in RAM would
          leave the on-disk turn reading as finished, which is the bug with an extra step.
        - **the flag for this wake**, so `_wake` leaves the item it is driving **pending** rather
          than committing it. Both are set here, together, so the live verdict and the persisted one
          cannot drift.

        `stopped` is the vendor's own word, **passed in rather than re-read**. It is the very value
        the verdict was computed from, back beside the call that produced it — and by the time this
        runs, the tool loop and a turn hook have both had their turn, either of which a later change
        could give a model call of its own. Re-reading the adapter here would then report *that*
        call's reason (or drop the field, since `kv` elides ``None``) on the one line this change
        exists to make greppable.

        What it deliberately does **not** do is retry with more room. The output budget is the
        operator's (`model_params.json`), and the harness silently raising a number it does not own
        to paper over a truncation would be tuning the agent behind the operator's back. Nor does it
        drive the model further here: finishing an interrupted turn is a thing this repo already
        does, once, in one place (`_wake._resume_orphan`), and a second mechanism for it would be a
        second thing to keep correct.

        **WARNING, not INFO**, for the reason the step cap is: the turn still returns a good-looking
        string, so nothing downstream *looks* wrong — which is exactly why the event has to be
        findable by a severity filter rather than buried in the INFO stream.
        """
        if ending:
            self.output_truncated = True
            messages.append(Message.system(_TRUNCATED_NOTE))
            _progress(on_progress)
        provider, model = describe_provider(self.provider)
        _log.warning(
            "turn truncated %s",
            kv(
                provider=provider,
                model=model,
                finish_reason=stopped,
                # One spelling of a position, the `llm end` line's (issue #782): `n/max`.
                step=f"{step}/{self.max_steps}",
                outcome="unfinished" if ending else "continued",
                reason=OUTPUT_BUDGET,
            ),
        )

    def _reserve_summary(
        self, messages: list[Message], on_progress: Callable[[], None] | None = None
    ) -> Message:
        """One out-of-budget provider call for a self-authored progress report.

        The invariant: the model owns all N steps it was promised; this reserve call is the
        *harness's*, made only after step N completed with the model still emitting tool calls
        (the old `EngineError` condition, issue #243). ``tools=None`` withholds the harness's
        **function** tools, and the nudge asks the model to wrap up in plain text — what got done,
        what remains, what the next turn should do.

        **The report is unspoken** (issue #293). It once became the message posted to the timeline;
        it is now journaled (`log_unspoken`, ``kind=reserve``) and shown to the model's own next
        turn, never posted. That is what it was always *for* — it is addressed to the operator and
        to the next turn ("what remains", "what the next turn should do"), which is not a thing a
        peer asked to read. A cap event still produces the transparent research artifact; it just
        stopped being other people's mail.

        Withholding is *not* uniform, and this method does not pretend it is: ``tools=None`` does
        not stop a server-side built-in (``web_search``, code execution) an adapter offers from
        resolving *in-call* on the xAI / OpenAI-Responses / OpenRouter surfaces — it still returns
        the model's text, so the report still lands. The one case that must not silently swallow
        the turn is a reply with **no usable text** (a lone tool call, empty completion): the
        issue's "where a surface can't force text, document the fallback" clause. So a reply
        carrying no text is treated as a reserve failure — `EngineError`, which the wake degrades
        to the short canned note — and, critically, its (tool-call-only) turn is **not** persisted,
        because a dangling assistant tool-call with no following tool result would make the *next*
        wake's transcript malformed and crash every turn until cleared.

        A text reply persists as a clean text-only turn (any stray tool calls dropped — they were
        never run). Only the reserve call erroring, or producing no text, falls back to the canned
        note, the fallback-of-the-fallback.
        """
        messages.append(Message.system(_RESERVE_NUDGE))
        try:
            # Its give-up is caught below, so it never defers the wake (issue #957).
            reply = self._ask(messages, None, deferrable=False)
        except Exception as exc:  # surface as EngineError; the wake posts the canned note
            _log.warning("Reserve summary call failed after the step budget was spent: %s", exc)
            raise EngineError(
                f"Step budget of {self.max_steps} spent and the reserve summary call failed: {exc}",
                reason="reserve_failed",
            ) from exc
        if not (reply.content and reply.content.strip()):
            # No usable text — most often a lone tool call, since withholding the harness's
            # function tools doesn't stop a server-side built-in from resolving in-call. Do NOT
            # persist the reply: a dangling assistant tool-call turn poisons the next wake. Fall
            # back to the canned note (the documented last resort).
            _log.warning("Reserve summary produced no text; falling back to the canned note.")
            raise EngineError(
                f"Step budget of {self.max_steps} spent and the reserve summary produced no text.",
                reason="reserve_empty",
            )
        # Persist a clean text-only turn — drop any tool calls the model emitted alongside the
        # text (they were never run, and a dangling tool-call turn would break the next wake). The
        # server-tool record stays (issue #727): a built-in that resolved in-call *did* run, and a
        # report that cites it with no record behind it is the claim a later wake retracts.
        summary = Message.assistant(content=reply.content)
        summary.server_tools = reply.server_tools
        messages.append(summary)
        _progress(on_progress)  # the reserve report IS this turn's terminal narration — persist it
        return summary

    def run_tool(self, name: str, arguments: dict) -> str:
        """Run one tool call outside the loop, and return its text result (issue #297).

        The recovery's seam. A wake killed mid-tool-chain leaves calls whose results were never
        recorded; for the four platform creates — the only calls a deterministic idempotency key can
        make safe to re-execute — the recovering wake re-runs them *here*, under the key the dead
        wake minted, before handing the transcript back to the model to finish. Any images the tool
        returns are dropped: this is a repair of the transcript, not a turn, and there is no model
        call in flight to show them to.

        It shares `_run_tool`'s contract exactly — a failure comes back as text the model can read,
        never as an exception — because the model reading it cannot tell, and must not need to tell,
        a call that failed live from one that failed on re-issue.
        """
        return _split_result(self._run_tool(name, arguments, reissue=True))[0]

    def _run_tool(
        self,
        name: str,
        arguments: dict,
        *,
        reissue: bool = False,
        repeats: Repeats | None = None,
    ) -> str | ToolResult:
        """Run one tool call — unless the turn has already seen it refused too often in a row.

        `repeats` is the turn's streak (issue #1038, `_repeats`): a call identical to one refused the
        same way `_repeats.LIMIT` times in a row is not run, and the model is told so in words that
        are not the error it has stopped hearing. ``None`` (the recovery's re-issue, and a caller
        outside the loop) runs every call, as before.
        """
        if repeats is not None and (notice := repeats.refusal(name, arguments)) is not None:
            # Under the executor the call's own refusals named, so one loop is one series.
            try:
                executor = getattr(self.tools.get(name), "executor", HARNESS_EXECUTOR)
            except KeyError:  # an unknown name: the harness answered it, as it did each time
                executor = HARNESS_EXECUTOR
            self._log_tool(
                name,
                self._clock(),
                executor=executor,
                reason=REPEATED_REFUSAL,
                error="the same call was refused the same way in a row too often; not run",
            )
            return notice
        result, reason = self._dispatch(name, arguments, reissue=reissue)
        if repeats is not None:
            repeats.record(name, arguments, reason, _split_result(result)[0])
        return result

    def _dispatch(
        self, name: str, arguments: dict, *, reissue: bool = False
    ) -> tuple[str | ToolResult, str | None]:
        """Run one tool call, turning any failure into a result the model can read.

        Returns the result and the ``reason=`` its `tool end` line carried (``None`` for a call that did
        its work), which is how the turn's streak of refusals is kept.

        Errors are fed back as the tool's output rather than raised: a model that
        called a missing tool or passed bad arguments can see what went wrong and
        try again, which is how a real agent recovers.

        Every outcome also leaves a log line (`_log_tool`), because feeding a failure back to
        the model makes it *invisible to the operator*: before this, a tool that failed on
        every call looked, in the journal, exactly like one that worked — the step ledger
        names which tools a step called, never whether they succeeded.
        """
        started = self._clock()
        try:
            tool = self.tools.get(name)
        except KeyError:
            # A server-side built-in the model tried to invoke as a *function* — the
            # OpenRouter/GLM pass-through flake (issue #245). The generic "no tool named X"
            # reads as "your tool is gone" and sends the model into a retry spiral, so a
            # configured built-in gets targeted guidance back to its working (automatic) path;
            # a genuinely unknown name still gets the generic error below.
            if name in self.server_builtins:
                return _server_builtin_guidance(name), self._log_tool(
                    name,
                    started,
                    reason="server_side",
                    error=f"{name!r} is server-side, not a function",
                )
            if name in self.withheld_tools:
                return f"Error: {self.withheld_tools[name]}", self._log_tool(
                    name, started, reason="withheld", error=f"{name!r} is withheld"
                )
            return f"Error: no tool named {name!r}.", self._log_tool(
                name, started, reason="unknown_tool", error=f"no tool named {name!r}"
            )
        executor = getattr(tool, "executor", HARNESS_EXECUTOR)
        # The harness's own elision marker, copied out of the model's context into a call it is
        # making (issue #576): run it, and a fragment goes out saying "the full value was sent".
        # Refused on both seams, the live dispatch and the recovery's `run_tool`, because both
        # arrive here — told apart only in what the model is told happened (`refusal`).
        marker = archive_marker(arguments)
        if marker is not None:
            return refusal(marker, reissue=reissue), self._log_tool(
                name,
                started,
                executor=executor,
                reason="elision_marker",
                error="arguments carry a harness elision marker",
            )
        # A call that cannot bind to `run()` — an unknown, missing or misspelled argument (issue
        # #779) — is refused in words that name what the tool takes, rather than let Python's own
        # `TypeError`, which names none of it, become the result the model has to correct from.
        fault = _arguments.problem(tool, arguments)
        if fault is not None:
            return _arguments.refusal(name, fault, reissue=reissue), self._log_tool(
                name, started, executor=executor, reason="invalid_arguments", error=fault
            )
        # The run is the one part of a call that starts: everything above refused it before it ran,
        # and those refusals end alone. `tool_use` writes the `tool start` and closes it should the
        # run be cut off by a stop; every return below ends it on the run's one `tool end` line.
        # The meter a tool that buys vendor work records it on (`_observability.metered`), so that
        # line carries the vendor, model and fee (issue #758).
        with tool_use(name=name, executor=executor) as use, tool_meter() as meter:
            try:
                result = tool.run(**arguments)
            except PublishRefused as exc:
                # The refusal is the whole result, in its own words (issue #1087): nothing broke, and
                # the agent's next move is in the sentence. It names the credential, never the value.
                told = exc.reissued() if reissue else str(exc)
                return told, self._log_tool(
                    name,
                    started,
                    executor=executor,
                    meter=meter,
                    reason="publish_refused",
                    error=told,
                    use=use,
                )
            except Exception as exc:  # noqa: BLE001 - any tool failure becomes model-readable
                return f"Error running {name!r}: {exc}", self._log_tool(
                    name,
                    started,
                    executor=executor,
                    meter=meter,
                    reason="exception",
                    error=str(exc),
                    use=use,
                )
            if reissue and meter.reissued is not None:
                result = meter.reissued
            return result, self._log_tool(name, started, executor=executor, meter=meter, use=use)

    def _log_tool(
        self,
        name: str,
        started: datetime,
        *,
        executor: str = HARNESS_EXECUTOR,
        meter: ToolMeter | None = None,
        reason: str | None = None,
        error: str | None = None,
        use: ToolUse | None = None,
    ) -> str | None:
        """The run's one `tool end` line, a WARNING carrying the error text when it failed.

        Returns the line's ``reason=`` (``None`` when it said ``outcome=ok``): the one verdict on the
        run, whether the engine refused it, the tool raised, or the tool's meter recorded a failure.

        The line is the ledger entry (name, executor, duration, outcome — and the vendor work the
        tool's meter recorded) that says a tool ran at all. A failure with error text makes it a
        WARNING, which a log filter set to `WARNING` and above still sees, so a tool failing in
        production surfaces without anyone having to trawl `INFO`; the text rides it as ``error``,
        beside the ``target`` the run asked for (`telemetry/contract.md` → ``tool end``). The model
        still receives the text as the tool's result.

        A tool whose vendor call failed and that turned the failure into text for the model (every
        media tool does, so the model can read why) still failed: its meter holds the fault, so the
        line says ``outcome=error`` with the fault's slug rather than reporting a refusal as a run.
        A tool with no vendor work to blame says the same through `tool_failed` (issue #822).

        `use` is the run's `tool_use` block, whose ``call`` this line carries as the run's end
        (issue #1102). A call refused before it ran has none, and its line stands alone.
        """
        elapsed = (self._clock() - started).total_seconds()
        work = meter.fields() if meter is not None else {}
        failure = meter.failure if meter is not None else None
        if reason is None and failure is not None:
            reason = _reason(failure) if isinstance(failure, ProviderError) else "exception"
            error = str(failure)
        elif reason is None and meter is not None and meter.verdict is not None:
            reason, error = meter.verdict
        log_tool(
            name=name,
            executor=executor,
            outcome=_outcome(reason),
            seconds=elapsed,
            reason=reason,
            error=error,
            status=meter.status if meter is not None else None,
            target=meter.target if meter is not None else None,
            cut_at=meter.cut_at if meter is not None else None,
            call=use.call if use is not None else None,
            **work,
        )
        if use is not None:
            use.ended = True
        return reason


def _unique_call_ids(reply: Message) -> Message:
    """`reply`, with every tool call's id **unique within it** — the one place this is made true.

    A call is paired with its result by id, within its own turn's run: `_session._results` (what the
    cap may bound), `heal_interrupted_calls` (what a killed wake left unanswered) and
    `_idempotency.creates` (the ordinal a key is minted from) all key on it. So all three *assume*
    two calls in one response never share an id — and nothing made it so, because an id is the
    vendor's string and every adapter passes it through verbatim. A response carrying two calls with
    the same id, or two empty ones, collapsed that pairing (issue #578): once the first call's result
    landed, the second create read as answered, so it was capped on disk **while still in flight**,
    and a wake killed then left it unhealed and never re-issued. The recovery's promise to heal
    every interrupted create silently did not hold.

    Normalized **here**, where every adapter's answer enters the loop, rather than in each adapter:
    one rule in one place, and a provider a developer writes in an afternoon is covered without
    having to know it exists. The first call to use an id keeps it, byte for byte, so a vendor that
    behaves (every one the fleet runs) is untouched and this costs nothing. A repeat or an empty id
    is renamed to `<id>-<n>` (`call-<n>` for an empty one), the first such name that no call in the
    reply already uses. The renamed id is what the transcript and the next request carry; the
    vendor pairs its own history by the ids it is sent, so a consistent rename is all it needs. It is
    logged at WARNING on its own head, because a vendor doing this is a fact worth knowing and not a
    `tool end` line: nothing ran.
    """
    taken = {call.id for call in reply.tool_calls if call.id}
    kept: set[str] = set()
    renamed: list[str] = []
    for call in reply.tool_calls:
        if call.id and call.id not in kept:
            kept.add(call.id)
            continue
        base, n = call.id or "call", 1
        while f"{base}-{n}" in taken:
            n += 1
        renamed.append(f"{call.id or '(empty)'}>{base}-{n}")
        call.id = f"{base}-{n}"
        taken.add(call.id)
        kept.add(call.id)
    if renamed:
        _log.warning("tool_call_ids rewritten %s", kv(renamed=",".join(renamed)))
    return reply


def _progress(on_progress: Callable[[], None] | None) -> None:
    """Call the persist hook **after** work has already happened — and never break the turn.

    The asymmetry with the pre-dispatch call in `run` is the whole design, so it is worth saying
    plainly. *That* one must fail the turn: nothing had run, so stopping costs nothing and
    continuing would run tools with no record of them. *These* fire after a tool has already
    executed — the message is on the timeline, the image is generated and paid for — and killing
    the turn there restores nothing and undoes nothing. So the failure is logged and the turn
    carries on.

    Losing one of these is genuinely survivable, which is why it is allowed to be: the assistant
    turn naming the call is already on disk from the pre-dispatch write, so a wake killed after a
    lost save is still *resumed* rather than re-driven — the recovery simply heals one more call as
    "outcome unknown" instead of reading its result. A worse answer, never a wrong one.

    The ERROR is the point. A save that quietly stopped working would leave every wake looking
    healthy, right up until the one that gets killed, with nothing in the journal to say why.
    """
    if on_progress is None:
        return
    try:
        on_progress()
    except Exception as exc:  # noqa: BLE001 - a failed persist degrades the turn; it never ends it
        _log.error("Could not persist a turn in progress; some of its work may be lost: %s", exc)


def is_truncation_note(message: Message) -> bool:
    """Is this system turn `_TRUNCATED_NOTE` — the marker that unfinishes a cut-off turn? (#490)

    The recovery's reader for it, living beside the constant it is written from, for the reason
    `is_step_note` does: a reader that spells the marker for itself drifts from the writer the
    first time the wording is touched, and nothing fails when it does — here, the classifier would
    simply, silently, stop recognizing a truncated turn and go back to re-driving it forever.

    Matched whole, not by prefix: the note is one fixed sentence the harness composes, never a
    template, so there is nothing for a prefix match to buy and a peer's message quoting it back
    would be the only thing it could ever gain.
    """
    return message.role == "system" and (message.content or "").strip() == _TRUNCATED_NOTE


def is_step_note(message: Message) -> bool:
    """Is this system turn one of `_step_note`'s live step-counter notes?

    The step ledger is a *permanent* resident of the transcript — the notes are tiny and never
    evicted, but a step budget of 24 lays one down per model call, forever — so the
    context-attribution line reports them as their own section rather than folding them in with
    the charter (`_attribution`). Answering that needs a way to recognize one, and this is it.

    Keyed on the two constants the note is *written* from, and living beside them for the same
    reason `_context._SUMMARY_MARKER` and `_context.is_summary` live together: a reader that
    spells a marker for itself drifts from the writer the first time the note's wording is
    touched, and nothing fails when it does — the section simply, silently, starts reporting zero.

    **Both** constants, because the header alone is not unique. The brief's own time anchor
    (`_wake._now_line`) opens identically, and while it is never persisted today, a recognizer
    that would misread it is one restored legacy transcript away from attributing the whole brief
    to the step ledger. `_STEP_NOTE_MARKER` is what only a step note carries.
    """
    content = message.content or ""
    return (
        message.role == "system"
        and content.startswith(_STEP_NOTE_HEADER)
        and _STEP_NOTE_MARKER in content
    )


def _step_note(step: int, max_steps: int, now: datetime) -> str:
    """The live step-counter note appended before one provider call.

    Time first (a fresh per-step UTC stamp, because a long wake spans minutes and the model's
    clock otherwise goes stale after the once-per-wake brief), then the step line. While there is
    room it is terse — `Step N of M.`; in the final stretch (`_ESCALATION_THRESHOLD` steps or
    fewer remaining, counting the current one) it escalates to strategic guidance so the model
    lands cleanly instead of being cut off mid-tool.

    The escalation names the `messages` tool (issue #295). "Which takes a tool call" is a reminder
    only to a model that already knows *which* tool; to the one that does not, it is a riddle posed
    at the exact moment its steps are running out.

    Both fixed parts are composed from the constants `is_step_note` reads, so the note the model
    sees and the note the attribution line recognizes can never be two different notes.
    """
    header = f"{_STEP_NOTE_HEADER}{now:%Y-%m-%d %H:%M:%S} UTC"
    counter = f"{_STEP_NOTE_MARKER}{step} of {max_steps}."
    remaining = max_steps - step + 1  # steps left, counting this one
    if remaining > _ESCALATION_THRESHOLD:
        return header + counter
    escalation = (
        " Steps are running low. Prioritize the most important remaining actions — including "
        "anything you still mean to say on a timeline, which means calling the `messages` tool — "
        "summarize progress cleanly, and if work remains, schedule a follow-up task addressed to "
        "yourself before you "
        f"run out. Step {max_steps} is your final action step — end it with plain text to finish "
        "cleanly. Never ignore the step counter; treat it as a hard constraint."
    )
    return header + counter + escalation


def _step_action(reply: Message, extend: bool) -> str:
    """A step's action for the log line: the tool name(s) it called, or ``final reply``.

    A turn that carried tool calls logs them by name; one that settled to text logs
    ``final reply``. A turn-hook continuation with no tool calls logs ``hook continue`` — it is
    not the model's final word, so it must not read as one in the ledger.
    """
    if reply.tool_calls:
        return "tools=" + ",".join(call.name for call in reply.tool_calls)
    return "hook continue" if extend else "final reply"


def _outcome(reason: str | None) -> str:
    """``ok`` or ``error`` — the one word a tool line's outcome field can carry."""
    return "ok" if reason is None else "error"


def _server_builtin_guidance(name: str) -> str:
    """The targeted message for a server-side built-in mistakenly called as a function (#245)."""
    return (
        f"{name} runs server-side — you don't call it as a function. State what you want to find "
        "in your text and the search runs automatically. Do not retry this function call."
    )


def _split_result(
    result: str | ToolResult,
) -> tuple[str, list[ImageContent], list[VideoContent], list[AudioContent]]:
    """Normalize a tool's return into (text, images, videos, audios) — a plain `str` has only text."""
    if isinstance(result, ToolResult):
        return result.text, result.images, result.videos, result.audios
    return result, [], [], []


def _image_names(images: list[ImageContent]) -> str:
    """The comma-joined filenames of a turn's images, `image` where one has no `alt`.

    The shared spelling behind every line that *names* a set of images — the shown caption,
    the withheld-note stand-in, and the degrade log — so the three never drift apart.
    """
    return ", ".join(image.alt or "image" for image in images)


def _caption(images: list[ImageContent]) -> str:
    """A one-line caption for an injected image turn, naming the images shown.

    It rides along as the user turn's text, so a provider that cannot render
    images still sees *what* was shared, and it stays as the breadcrumb after the
    pixels are evicted.
    """
    return f"(Showing image: {_image_names(images)})"


def _withheld_caption(media: list[ImageContent] | list[VideoContent]) -> str:
    """`_caption`'s stand-in when the model has no image input (issues #316, #471).

    Names the file(s) and says plainly they were described, not shown — so a text-only model
    reads an honest line instead of a caption promising a picture it never received. The
    description itself rode the tool result (`_describe`), so this only has to say the media is
    withheld and why. Shared by the image path and the video path's last tier, deliberately: a
    text-only model's experience of a still and of a clip is the same experience, and two
    wordings for it would be two things to keep in step.
    """
    names = ", ".join(item.alt or "file" for item in media)
    return f"(No image input on this model — {names} was described above, not shown.)"


def _sound_name(recording: AudioContent) -> str:
    """A recording's name for a caption or a log line."""
    return recording.alt or "audio"


def _out_of_hearing(recording: AudioContent) -> str:
    """The caption of a recording taken out to make room, true to whether it was ever played."""
    name = _sound_name(recording)
    if recording.heard:
        return (
            f"({name} was played to you here. It is no longer in hearing, to make room for newer "
            "audio. Listen again to hear it.)"
        )
    return (
        f"({name} was not played: with the audio after it, it is more than this model hears at once. "
        "Listen to it on its own.)"
    )


def _refused_sound(recording: AudioContent, exc: Exception, *, among: int) -> str:
    """The caption of a recording taken out on the vendor's refusal, blaming it only where it is known."""
    name = _sound_name(recording)
    if among > 1:
        return (
            f"({name} was not played: the model's vendor refused {among} recordings sent together, "
            f"saying: {exc} It did not say which. Listen to each on its own, one call at a time.)"
        )
    if recording.heard:
        return (
            f"({name} was played to you here. It is no longer in hearing: the model's vendor refused "
            f"to take it again, saying: {exc})"
        )
    return f"({name} was not played: the model's vendor refused it, saying: {exc})"


def _media_name(clip: VideoContent) -> str:
    """A clip's display name for a caption or a log line."""
    return clip.alt or "video"


def _native_watch(clip: VideoContent) -> Any:
    """The clip as the video-native tier sends it — cut to the agent's window where it can be.

    Imported here rather than at module scope for the reason `_frames_of` is: the engine is the one
    module every install loads, and it must not pull in the video decoder on a wake that never
    watches anything.
    """
    from basecradle_harness._video import native_watch

    return native_watch(clip)


def _video_caption(watched: Any) -> str:
    """The caption on a natively-shown video turn — the breadcrumb left after eviction.

    Three states, because there are three things that can have happened to a window the agent asked
    for (`_video.NativeWatch`): none was asked for (byte-identical to what this always said, which
    is the regression bar); one was asked for and **applied**, so the caption names the window that
    was actually sent (issue #482); or one was asked for and could not be applied, which is the
    #481 clause saying so rather than letting the model reason about a perception it did not have.
    """
    name = _media_name(watched.clip)
    if watched.clause is None:
        return f"(Showing video: {name})"
    if watched.span is not None:
        return f"(Showing video: {name} — {watched.clause}.)"
    return f"(Showing video: {name} — the whole clip: {watched.clause}.)"


def _unsampled_caption(clip: VideoContent, error: Exception) -> str:
    """The caption when a clip reached a vision model but would not decode into frames.

    Distinct from `_withheld_caption` on purpose: *"this model cannot see video"* and *"this file
    would not open"* are different facts, and a model told the first when the second is true will
    reason about its own capabilities instead of about a broken file.
    """
    return (
        f"({_media_name(clip)} could not be sampled into frames — {error} "
        "It was described above, not shown.)"
    )


def _frames_of(clip: VideoContent) -> tuple[str, list[ImageContent]]:
    """Decode a clip into the frames a vision-only model is shown, honoring the agent's request.

    Imported here rather than at module scope so the engine — the one module every install
    loads — does not pull in the video decoder on a wake that never watches anything.
    """
    from basecradle_harness._video import decode_data_url, sample_frames

    sampling = clip.sampling
    return sample_frames(
        decode_data_url(clip.url),
        name=_media_name(clip),
        every=sampling.every,
        start=sampling.start,
        end=sampling.end,
    )


def _evict_images(shown: list[Message]) -> None:
    """Drop the payload from injected media turns once the model has answered.

    The model has already seen the image (or the clip, or its frames) and folded it
    into its reply, so the raw bytes need not persist into the transcript — keeping
    them would re-send and re-bill the media on every later turn. The text caption
    stays as a breadcrumb, so the conversation still reads coherently; looking again
    is a fresh, bounded, on-demand fetch.

    Video is evicted by exactly the same rule and for a sharper reason: a clip's
    base64 is orders of magnitude larger than a still's, so a single un-evicted
    video would dominate every later turn of that timeline's transcript, forever
    (Context Discipline — nothing replayed per wake may be unbounded).
    """
    for turn in shown:
        turn.images = []
        turn.videos = []
        turn.audios = []
