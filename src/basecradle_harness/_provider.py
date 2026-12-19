"""The brain contract.

A `Provider` is the model behind an agent. The contract is deliberately tiny:
one `chat` call that takes the conversation so far and the tools on offer, and
returns the model's next turn. Everything provider-specific — endpoints, auth,
payload shapes, tool-call encoding — lives inside an adapter.

Adding a provider is implementing this one method. That is the whole promise:
the engine depends on `Provider`, never on any concrete adapter.

**Capabilities: what an adapter may also answer, and what happens when it can't.** Beyond `chat`,
the harness asks an adapter a few optional questions and reads them by capability — never by a
vendor branch, and never fatally. Two belong to the context budget (issue #276):

- **`last_tokens_in: int | None`** — the input-token count the endpoint reported for the adapter's
  most recent call. Every shipped adapter records it beside the usage it already logs, and it is the
  compaction trigger: exact, free, and needing no tokenizer (which matters — GLM publishes none, so
  a client-side count could not be honest).
- **`context_limit() -> int | None`** — this model's context ceiling, answered however the adapter
  honestly can, and ``None`` when it cannot. xAI reads its SDK's ``max_prompt_length``; OpenRouter
  computes the live ceiling of the endpoints it would actually route to; OpenAI states no context
  window anywhere and so answers ``None``. There is deliberately **no static model→limit table** —
  it cannot express a router's reality and it rots silently.

One belongs to the delivery guarantee (issue #490):

- **`last_finish_reason: str | None`** — why the endpoint stopped generating on the adapter's most
  recent call, in the vendor's own words. Recorded beside `last_tokens_in`, off the one reader every
  adapter already feeds its `llm end` line (`_observability.finish_reason`), so no adapter grows a vendor
  branch for it. The engine reads it at exactly one moment — the reply that would **end** the turn —
  and asks one question of it (`_observability.truncated`): *did the output budget run out?* A final
  text cut off at ``length`` is a **fragment**, and the Delivery Guarantee reads a turn's terminal
  narration as its commit record — so a truncated one is filed as a model that finished and chose
  what to say, its claim settles, and the peer is never answered. Unanswered by an adapter it costs
  a truncation nobody detects, which is the pre-#490 behavior on every provider.

Two belong to the timeout policy (issue #589, `_timeouts`):

- **`bind_timeout_scale(scale: float) -> None`** — how much of its fitted generation budget the
  adapter's next calls get. Every shipped adapter fits each call's budget to the call (a fixed
  connect, and a generation budget from the request's size and output cap); ``1.0`` is that fit,
  and the engine and the describer bind `_timeouts.TIMEOUT_RETRY_SCALE` for the one retry a timeout
  earns, then ``1.0`` again (the reranker fits its own call, so it binds nothing). Sticky until the
  next bind, like `bind_conversation`.
- **`last_timeout: float | None`** — the generation budget, in seconds, applied to the most recent
  call, so the retry and give-up lines name the budget a timeout ran out of.

Unanswered, both fail safe: the adapter keeps whatever timeout it has, a timeout is still retried
once (without the larger budget), and the lines name no budget. An adapter that fits its timeouts
should also raise `ProviderTimeoutError` for one, so it is retried as a timeout — once, with more
time — rather than as a dropped connection.

Two more belong to prompt caching (issues #277, #431):

- **`cache_mode: "automatic" | "explicit" | "none"`** — how this adapter's endpoint reaches its
  prompt cache (`_caching`). ``automatic`` (OpenAI, xAI, OpenRouter today) and ``none`` mean the
  engine marks nothing; ``explicit`` (Anthropic) means the client must *mark* the cacheable prefix or
  there is no caching **at all**, and the engine places one breakpoint at the stable/volatile
  boundary of the message list it already maintains. An adapter that declares nothing resolves to
  ``automatic`` — the do-nothing default — so an adapter written before this capability existed is
  unaffected.

  **This one is a standing rule, not just a capability: no new provider adapter ships without
  declaring its `cache_mode`** (`CLAUDE.md` → Provider Capabilities). The other capabilities fail
  *safe* when unanswered — a missing `context_limit` costs a conservative floor, and a missing
  `last_tokens_in` costs a compaction that never fires. A missing `cache_mode` on an explicit-cache
  vendor fails **expensive and silent**: nothing errors, no log line changes, and the agent simply
  pays full freight on every token of every wake, forever. That asymmetry is why this question must
  be answered *before* the first agent on a new provider is provisioned, not after its first bill.

- **`bind_conversation(conversation: str | None) -> None`** — a routing key for a **per-server**
  prompt cache (issue #431). xAI keeps a cache entry on the one server that served the call, so a
  repeated prefix only pays out when the next call lands there; the fix is to send a stable
  conversation id, and the harness binds the **session id** — the string a transcript is keyed by,
  and therefore exactly the unit whose bytes repeat — before every turn. An adapter that needs no
  such key simply does not define the method, and nothing happens. ``None`` means *send no key*: an
  adapter must never fabricate an id, which would read as a fresh conversation on every call.
  This capability fails safe in the cost direction only — unbound, an agent keeps working and
  quietly re-pays for its prefix, which is why `_caching` records what it cost before it was found.
  Deliberately, it says only *which* conversation and never *where the key goes*: that is the
  adapter's, and it is not always a request field — on the ``xai-sdk`` it is gRPC call metadata, and
  binding it to the SDK's same-named ``conversation_id`` keyword instead reached no server at all
  (issue #433). **An adapter has not implemented this until something proves the key left the
  process**; a fake client cannot, so the native adapter's proof is a real gRPC server
  (`tests/test_xai_sdk_wire.py`).

A fifth belongs to perception (issue #228):

- **`supports_vision() -> bool | None`** — whether the configured model accepts image input. The
  asset-wake reads it before showing a peer's posted image to the model: ``True`` shows the image
  as before, ``False`` swaps it for its text description (a text-only model would otherwise be shown
  pixels it silently drops or an endpoint rejects), and ``None`` means *unknown*. Only OpenRouter
  implements it today, from the model's own ``architecture.input_modalities``; the OpenAI and xAI
  adapters answer nothing (every model they run is vision-capable, and per-model modality is not
  cheaply readable there). The gate **fails open** — absent, ``None``, or a raise all read as "show
  the image" — so a missing capability or a metadata hiccup never withholds an image from a
  vision-capable agent; only a *definite* ``False`` degrades. A text-only model on an OpenAI/xAI
  surface is thus the future gap that owns implementing this for its adapter, the same way an
  explicit-cache vendor owns `cache_mode`.
- **`audio_input() -> AudioInput | None`** — what the configured model takes as audio, in its vendor's
  published terms, or ``None`` (`_hearing`, issue #1122). The assets tool's `listen` plays a recording
  to a model that declares it and transcribes it for any other. It **fails closed**: an audio part sent
  to a model that takes none is a 400 that fails the wake. `OpenAIProvider` answers it, for the model
  OpenAI names; the tool reads the same declaration before the adapter exists (`_hearing.declared`).

And five describe the brain to the agent running on it (issue #564) — plain attributes, read into
the brief's ``brain`` part every wake (`_brief.render_brain`), so an agent asked which model it runs
answers from the call's own configuration rather than from a guess:

- **`model: str`** and **`provider: str`** — the model id and the endpoint vendor. Every shipped
  adapter has always carried both; the wake's bookend log line reads the same two
  (`_observability.describe_provider`), so the agent and its journal cannot disagree about them.
- **`sdk: str`** and **`surface: str`** — the ``AI_SDK`` package the adapter is and the wire surface
  it speaks (``openai`` + ``responses``/``chat``, ``xai-sdk`` + ``native``, ``openrouter`` +
  ``chat``).
- **`tuning: Mapping[str, Any]`** — what the adapter is tuned with on every call, which in a
  deployment is the operator's ``model_params.json`` after the harness-owned keys are stripped —
  on the ``openai`` SDK including the operator's part of ``extra_body``/``extra_headers`` and never
  the harness's wiring in them (`_basecradle._reported_tuning`). An empty mapping is a statement
  (*nothing is tuned*); an absent attribute is not, and the brief says nothing about tuning rather
  than claim the defaults apply.

Each is read alone, and a missing one costs only its own line; an adapter with no ``model`` gets no
``brain`` part at all, because naming a brain whose model is unknown would be the confabulation
this part exists to stop.

An adapter that implements none of them still works: the budget falls back to a conservative floor,
with no usage to read it never triggers compaction, a truncated turn goes undetected exactly as it
did before #490, its own timeout stands, nothing is placed on the wire, no conversation is bound,
every image is shown, no recording is played, and the brief simply names no brain. A capability is a question, not a contract.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from basecradle_harness._messages import Message, ToolSpec


@runtime_checkable
class Provider(Protocol):
    """A model that can hold a conversation and call tools.

    `chat` is given the full message history and the tools available this turn,
    and returns the model's next message — which may carry text, `tool_calls`,
    or both. The engine runs any tool calls, appends their results as `tool`
    messages, and calls `chat` again until the model answers with no more calls.
    """

    def chat(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None
    ) -> Message: ...
