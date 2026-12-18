"""The native OpenRouter adapter — models over OpenRouter's first-party Python SDK.

The third `Provider` adapter (after `basecradle_harness._openai.OpenAIProvider` and
`basecradle_harness._xai_sdk.XaiSdkProvider`): it reaches a model through OpenRouter's own
official SDK (`openrouter` on PyPI, ``OpenRouterTeam/python-sdk``) — a Speakeasy-generated,
httpx-backed client — no OpenAI-compatibility shim, no harness-owned HTTP. Selected by
``AI_SDK=openrouter`` (the package name), it is the brain for the @glm-5.2 peer (``z-ai/glm-5.2``)
and any other OpenRouter-hosted model.

OpenRouter speaks the OpenAI **chat** wire, so this adapter *reuses* the shared, transport-free
`basecradle_harness._openai_wire` translation exactly as the chat surface of the openai adapter
does — it is only *SDK plumbing*: build the request dict, call the SDK, parse
``response.model_dump()`` back. There is a second, fully-supported way to reach OpenRouter — the
``openai`` SDK pointed at ``openrouter.ai`` over its chat surface (see
`basecradle_harness._basecradle`) — so this native adapter and the openai-at-OpenRouter cell are
a permanent matrix, not either/or.

Single chat surface
-------------------
OpenRouter's Responses API is beta upstream, so this adapter declares a single ``chat`` surface;
``AI_SDK_SURFACE`` is left unset for it (and the openrouter-via-``openai``-SDK cell is likewise
gated chat-only in the config layer, with a clear error naming the fix).

Typed ``chat.send`` — the model-params caveat
--------------------------------------------
Unlike the ``openai`` SDK, OpenRouter's ``chat.send`` is fully **typed and keyword-only with no
``**kwargs``** — an unknown keyword raises ``TypeError`` at call time, and there is **no**
``extra_body`` escape hatch. So an operator's ``model_params.json`` reaches this SDK only through
the keys ``chat.send`` actually names (``temperature``, ``max_tokens``, ``reasoning``,
``reasoning_effort``, ``top_p``, …); a key it does not name is turned, in the error mapper, into
an actionable `ProviderError` naming ``model_params.json`` rather than a bare ``TypeError`` from
inside a wake.

Web search — a server tool
--------------------------
OpenRouter runs web search entirely server-side (its ``openrouter:web_search`` **server tool**,
issue #237): when the opted-in ``web_search`` built-in is active the adapter puts
``{"type": "openrouter:web_search", "parameters": …}`` on the chat ``tools`` array, OpenRouter
searches and feeds the results back, and returns a grounded, cited answer — the harness never
executes anything (the same safe-by-construction shape as the OpenAI/xAI web-search built-ins).
The ``parameters`` come verbatim from the operator's ``search_params.json``. The catch is on the
*response* side: the SDK's typed ``ChatResult`` does not model the ``url_citation`` annotations
the search returns, so they are recovered from the raw body via a response event hook
(`_ResponseCapture`) and footered by the shared `_openai_wire.message_from_chat` — see
`OpenRouterProvider._restore_annotations`.

Stateless per turn, like the wire it speaks: the full conversation is sent every call and the
harness owns history — this adapter never sets ``stream`` (it is non-streaming by contract).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import time
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from basecradle_harness._caching import AUTOMATIC
from basecradle_harness._context import is_context_overflow, request_chars
from basecradle_harness._deadline import bound_attempts
from basecradle_harness._exceptions import (
    ProviderAPIError,
    ProviderAuthError,
    ProviderBillingError,
    ProviderConnectionError,
    ProviderContextLengthError,
    ProviderError,
    ProviderPayloadTooLargeError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderServerError,
    ProviderTimeoutError,
)
from basecradle_harness._messages import Message, ToolSpec
from basecradle_harness._observability import (
    ServerToolTally,
    finish_reason,
    generation_id,
    generation_id_header,
    llm_attempt,
    log_answered_call,
    log_server_tools,
    read_answer,
    reported_cost,
    routed_web_searches,
    serving_endpoint,
    stamp_generation_id,
    token_counts,
)
from basecradle_harness._openai_wire import (
    chat_message_to_wire,
    chat_response_message,
    chat_tool_to_wire,
    message_from_chat,
    reasoning_to_send_back,
)
from basecradle_harness._timeouts import METADATA_TIMEOUT, CallTimeout, call_timeout, output_cap

_log = logging.getLogger("basecradle_harness")

#: OpenRouter's API root — supplied as the SDK ``server_url`` (its own default is the same host,
#: but the harness passes it explicitly so the config layer's ``AI_BASE_URL`` override flows here).
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
#: This adapter's single surface — declared for the SDK-scoped surface contract (issue #163).
#: OpenRouter's Responses API is beta upstream, so only the OpenAI-compatible ``chat`` wire ships;
#: ``AI_SDK_SURFACE`` is left unset for it.
SURFACES = ("chat",)
DEFAULT_SURFACE = "chat"
#: The endpoint vendor this adapter reaches — the native SDK talks only to OpenRouter, so it is a
#: class constant rather than a constructor arg. It rides the per-call log line as
#: ``provider=openrouter``.
PROVIDER = "openrouter"

#: Asks OpenRouter to state, on every response, **which endpoint it actually routed to** — the
#: ``openrouter_metadata`` block, which is opt-in and absent unless requested (issue #280). Sent on
#: every call: the fact it carries is not decoration but the difference between a routing review
#: reading a real distribution and reading a fabricated one. It is metadata only — it changes
#: nothing about how the call is served, billed, or answered.
ROUTING_METADATA_HEADER = {"X-OpenRouter-Metadata": "enabled"}

#: The model-facing name of the web-search built-in — the one server tool that ships (issue #237)
#: and the only one that consumes ``search_params.json``. Named so the config layer can gate the
#: search-params read on it without hardcoding the string.
WEB_SEARCH_BUILTIN = "web_search"

#: Model-facing built-in name → OpenRouter **server-tool** wire ``type``. A server tool rides the
#: chat ``tools`` array as ``{"type": <wire type>}`` and OpenRouter runs it entirely server-side —
#: the harness never executes it. ``web_search`` is the one that ships (issue #237); OpenRouter
#: offers more (``openrouter:datetime``, ``openrouter:bash``, …) that a future built-in slots in
#: here. A built-in name absent from this map is not an OpenRouter server tool and is skipped.
_SERVER_TOOL_TYPES = {WEB_SEARCH_BUILTIN: "openrouter:web_search"}


class _ResponseCapture:
    """An httpx ``response`` event hook that stashes the last response's parsed JSON body.

    Why the harness reads the raw body at all: the ``openrouter`` SDK's typed ``ChatResult`` only
    keeps the fields it models, and the web-search ``url_citation`` annotations are not among them
    (v0.11.3 has no ``annotations`` field) — so the adapter grafts them back from the raw body and
    they footer like every other web-search built-in (`OpenRouterProvider._restore_annotations`).

    That is now the *only* reason this exists. The serving endpoint used to be recovered here too,
    from the raw body's top-level ``provider`` — until that field turned out not to mean the serving
    endpoint at all (issue #280). Its replacement, the ``openrouter_metadata`` block, **is** modeled
    by ``ChatResult``, so it survives ``model_dump()`` and the adapter reads it there.

    The SDK still owns the request/response cycle; this only observes its result, so the "reach a
    model only through the vendor SDK" contract holds.

    Single-threaded by contract — one provider per agent, one wake at a time — so "last response"
    is unambiguous: the hook writes `last` during ``chat.send`` and the adapter reads it on the
    same thread immediately after. A non-JSON or error body just yields ``None`` (nothing to
    recover); the adapter only consults `last` on the success path.
    """

    def __init__(self) -> None:
        self.last: Any = None

    def __call__(self, response: httpx.Response) -> None:
        # Read (and cache) the body so both this hook and the SDK's own parse can consume it.
        #
        # A failure to *read* is not observation's to swallow (issue #788): it is the call failing —
        # a connection dropped mid-body, or the whole-attempt deadline (`_deadline`) cutting a
        # keepalive stream — and it propagates to the SDK exactly as its own read would have raised
        # it, so the adapter maps it to the transport or timeout class the engine retries. Swallowed,
        # it left the stream consumed and the SDK's own read failed on `StreamConsumed`, which no
        # mapper knows: a retryable fault turned into a fatal one.
        self.last = None
        response.read()
        try:
            self.last = response.json()
        except Exception:  # noqa: BLE001 - a body that isn't JSON simply leaves `last` as None
            self.last = None


def _watch_responses(client: Any, capture: _ResponseCapture) -> None:
    """Attach the response capture to whichever ``httpx`` client the SDK is driving.

    The SDK builds and owns its own client, reachable at ``sdk_configuration.client`` (the same
    handle `OpenRouterProvider.close` uses) — so the hook goes *there*, rather than the harness
    constructing an httpx client of its own to hand in. Same observation, one less moving part, and
    it works identically for an injected client (the seam tests) as for the one the SDK built.

    A client double without an httpx client underneath simply goes unwatched: `capture.last` stays
    ``None``, the endpoint field is omitted, citations go un-footered, and the reply is unaffected.
    Observability never breaks a turn.
    """
    http_client = getattr(getattr(client, "sdk_configuration", None), "client", None)
    hooks = getattr(http_client, "event_hooks", None)
    if isinstance(hooks, Mapping):
        # Through the property setter, which httpx normalizes — never by mutating its internals.
        http_client.event_hooks = {
            "request": list(hooks.get("request", ())),
            "response": [*hooks.get("response", ()), capture],
        }


def _http_client(client: Any) -> Any:
    """The ``httpx`` client an ``openrouter`` SDK client drives, or ``None`` (a test double)."""
    return getattr(getattr(client, "sdk_configuration", None), "client", None)


def apply_timeout(client: Any, budget: CallTimeout) -> bool:
    """Set `budget` on the ``httpx`` client an ``openrouter`` SDK client drives (issue #589).

    Through the client's public ``timeout`` property — the same handle `_watch_responses` sets its
    event hooks through, never the SDK's internals. The SDK builds each request with its client's
    default when no ``timeout_ms`` is in play, so what is set here is what the next request carries,
    phase by phase: the fixed connect, and the generation fitted to the call. The SDK's own
    ``timeout_ms`` cannot say that — it spreads one number across every phase.

    Shared by the brain adapter and the reranker, the two callers of this SDK, so the mapping from
    a budget to the wire is spelled once. ``False`` when there is no ``httpx`` client underneath (a
    test double): nothing was applied, and the caller must not claim a budget it did not set.
    """
    http_client = getattr(getattr(client, "sdk_configuration", None), "client", None)
    if not isinstance(http_client, httpx.Client):
        return False
    http_client.timeout = httpx.Timeout(**budget.phases())
    return True


def _server_tool_objects(
    builtins: Sequence[str], web_search_params: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    """The active built-ins as OpenRouter server-tool wire objects, in order.

    Each known built-in name becomes ``{"type": <wire type>}``; the ``web_search`` tool also
    carries the operator's ``search_params.json`` verbatim as its ``parameters`` block when any is
    set (absent/empty → the bare object, letting OpenRouter's defaults ride). A name that is not a
    known OpenRouter server tool is skipped rather than sent as an unknown tool the endpoint would
    reject — the resolver only feeds names an active plugin claimed, so in practice this is
    ``web_search`` alone today.
    """
    objects: list[dict[str, Any]] = []
    for name in builtins:
        wire_type = _SERVER_TOOL_TYPES.get(name)
        if wire_type is None:
            continue
        obj: dict[str, Any] = {"type": wire_type}
        if name == "web_search" and web_search_params:
            obj["parameters"] = dict(web_search_params)
        objects.append(obj)
    return objects


def require_openrouter_sdk():
    """Import and return the ``openrouter`` package, or raise a clear "no LLM, by design" error.

    The core has **no** vendor-SDK dependency — an ``AI_SDK=openrouter`` agent installs only the
    extra (``pip install 'basecradle-harness[openrouter]'``). With it absent the harness genuinely
    cannot reach a model, so this fails loud and actionable at provider construction rather than
    letting a bare ``ModuleNotFoundError`` surface from inside a wake.
    """
    try:
        import openrouter  # lazy: the core must import without the vendor SDK
    except ModuleNotFoundError as exc:  # pragma: no cover - exercised via monkeypatched import
        raise ProviderError(
            "The 'openrouter' SDK is not installed, so the harness has no way to reach a model "
            "(this is by design — the core depends on no vendor SDK). Install the SDK your "
            "agent's AI_SDK names: pip install 'basecradle-harness[openrouter]'."
        ) from exc
    return openrouter


class OpenRouterProvider:
    """A `Provider` backed by OpenRouter's official ``openrouter`` SDK (chat wire).

    Satisfies the `Provider` protocol — the engine cannot tell it from any other adapter — but
    every model call goes through the ``openrouter`` package, no harness-owned HTTP. The wire
    translation is the shared `basecradle_harness._openai_wire` (OpenRouter speaks the OpenAI chat
    wire), so this class is just SDK plumbing.

    Args:
        model: The OpenRouter model id, vendor-prefixed (e.g. ``"z-ai/glm-5.2"``).
        api_key: The OpenRouter bearer token. Falls back to ``AI_API_KEY`` when omitted.
        base_url: The API root, passed to the SDK as ``server_url``. Defaults to OpenRouter's own.
        timeout: A **fixed** generation budget in seconds, overriding the fit — for a library
            caller that knows its calls. ``None`` (the default, and every deployment: the config
            layer owns this key) fits every call to its size and output cap
            (`basecradle_harness._timeouts`, issue #589). The connect budget is fixed either way.
        client: An already-built ``openrouter.OpenRouter`` (or compatible). The seam tests inject a
            client through, so the httpx client need not be constructed; built when omitted.
        builtin_tools: The active server-side built-ins to enable, as model-facing names
            (``"web_search"``). Resolved from the active tool plugins and turned into OpenRouter
            server-tool objects (`_server_tool_objects`) that ride the chat ``tools`` array ahead
            of the custom function tools each turn. A name that is not a known OpenRouter server
            tool is skipped. Empty (the default) → no server tool is sent.
        web_search_params: The operator's ``search_params.json``, passed verbatim as the
            ``openrouter:web_search`` tool's ``parameters`` block (engine, result caps, domain
            filters, …). ``None``/empty → the bare tool object, so OpenRouter's own defaults ride.
        default_params: Extra keyword parameters passed to ``chat.send`` on every call, sourced
            from the operator's ``model_params.json`` (e.g. ``temperature=0.2``,
            ``reasoning={"effort": "high"}``). ``model``, ``messages``, ``tools`` always take
            precedence. Because ``chat.send`` is typed with no ``**kwargs``, a key it does not name
            raises a ``TypeError`` mapped to an actionable `ProviderError` (see `_ErrorMapper`).
    """

    #: How this adapter's endpoints reach their prompt cache (issue #277). OpenRouter passes caching
    #: through to whichever upstream serves the call, and the endpoints the fleet routes to cache
    #: **automatically** — verified live rather than trusted: a `z-ai/glm-5.2` probe returned
    #: ``cached_tokens: 238277`` billed at the cache-read rate while OpenRouter's own
    #: ``supports_implicit_caching`` metadata read ``false`` on every one of that model's endpoints.
    #: That is exactly why the mode is *declared* here and never inferred from provider metadata.
    #:
    #: What it does **not** claim is a hit (issue #372): the mode says what the *wire* needs, and
    #: behind a router the cache lives at whichever upstream served the call — so a hit also needs
    #: the next call to land there, which is the router's decision and not the engine's. Measured on
    #: ``z-ai/glm-5.2``: most endpoints cache a repeated prefix in full, two (Novita, DeepInfra)
    #: cache none of it, and one (Fireworks) caches about half. `basecradle_harness._caching` carries
    #: the reasoning and the fixes that were measured and rejected; the operator's ``provider``
    #: routing pin is the only lever, and `context_limit` reads it so using it stays honest.
    #:
    #: Same stated exception as the `openai` adapter: routed at an explicit-cache model
    #: (``anthropic/claude-*``), a pass-through router needs breakpoints and this declaration would
    #: be wrong. Not a live cell; closing it means answering from the routed model, not the adapter.
    cache_mode = AUTOMATIC

    #: The ``AI_SDK`` this adapter is, and the one surface it speaks. Read with `provider`, `model`
    #: and `tuning` into the brief's ``brain`` part (issue #564).
    sdk = "openrouter"
    surface = DEFAULT_SURFACE

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        client: Any | None = None,
        builtin_tools: Sequence[str] = (),
        web_search_params: Mapping[str, Any] | None = None,
        **default_params: Any,
    ) -> None:
        self.model = model
        self.provider = PROVIDER
        #: The input-token count OpenRouter reported for this adapter's most recent call — the
        #: exact, free, tokenizer-free trigger the context budget compacts on (issue #276). It
        #: matters most here: GLM publishes no tokenizer, so a client-side count could not even be
        #: honest. ``None`` until the first call answers.
        self.last_tokens_in: int | None = None
        #: Why the endpoint stopped generating on that same call, in the vendor's own words —
        #: the delivery guarantee's capability (issue #490). The engine asks one question of it, on
        #: the reply that would end the turn: was the output budget spent mid-sentence? ``None``
        #: until the first call answers, and whenever the vendor said nothing.
        self.last_finish_reason: str | None = None
        #: Memoized answer to `supports_vision` (issue #228): a model's vision capability is a
        #: property of the model, not the turn, so it is read from OpenRouter at most once. ``None``
        #: means *not yet known* **or** last read was inconclusive — either way the next call retries,
        #: so a one-time metadata hiccup never permanently disables the gate in a long-lived process.
        self._sees_images: bool | None = None
        #: Memoized answer to `supports_video` (issue #471), read from the same
        #: ``architecture.input_modalities`` **field** as `supports_vision` — but its **own** memo
        #: and its own read: two independent questions, so neither may be answered by the other's
        #: cached verdict. ``None`` means *not yet known* **or** last read was inconclusive, exactly
        #: as for vision, so a metadata hiccup never permanently pins a model to a lower tier.
        self._sees_video: bool | None = None
        #: The generation budget, in seconds, this adapter applied to its most recent call — read
        #: for the retry and give-up lines, so a timeout names the budget it ran out of (#589).
        #: ``None`` until the first call, and whenever the client offered no way to apply one.
        self.last_timeout: float | None = None
        #: How much of its fitted budget the next call gets (`bind_timeout_scale`).
        self._timeout_scale = 1.0
        self._fixed_timeout = timeout
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._default_params = default_params
        # Server-tool objects are config-time constant (they don't vary per turn), so build them
        # once here rather than on every `chat` call.
        self._server_tools = _server_tool_objects(builtin_tools, web_search_params)
        self._openrouter = require_openrouter_sdk()
        if client is not None:
            self._client = client
        else:
            key = api_key or os.environ.get("AI_API_KEY")
            if not key:
                raise ValueError(
                    "No API key: pass api_key=... or set the AI_API_KEY environment variable."
                )
            self._client = self._openrouter.OpenRouter(
                api_key=key,
                server_url=base_url or None,
                # **No `timeout_ms`**, on purpose (issue #589). The SDK spreads that one number
                # across every phase of the request — connect and read alike — so it cannot say
                # "ten seconds to reach the endpoint, as long as the answer needs to arrive". Left
                # unset, each request takes its client's own `httpx.Timeout`, which `_apply_timeout`
                # sets per call from the fit.
                #
                # Disable the SDK's default 5xx retry. Its Speakeasy default backs off up to
                # ~1 hour (BackoffStrategy max_elapsed 3_600_000ms) on a persistent 5xx, which
                # would hang a wake far past the per-attempt timeout. The engine's bounded retry is
                # the one policy for every adapter (`basecradle_harness._retry`); a second one
                # inside the SDK would compose with it, and would re-send a timed-out request into
                # the same wall.
                retry_config=None,
            )
        # Watch every response: the raw body is the only place the web-search citations live (the
        # typed ChatResult drops them). The cost is one extra parse of a small completion body
        # against a model call measured in seconds.
        self._capture = _ResponseCapture()
        _watch_responses(self._client, self._capture)
        # The fitted budget is a deadline on the whole attempt, not only on a silence: OpenRouter
        # sends a keepalive every few seconds while a non-streaming answer is written (issue #788).
        bound_attempts(_http_client(self._client))

    @property
    def tuning(self) -> dict[str, Any]:
        """The keyword parameters this adapter adds to every call — for an agent's brain, its
        ``model_params.json``.

        What the brief's ``brain`` part tells the agent it is tuned with (issue #564). A deep copy,
        because the fleet's tuning is nested (``reasoning: {"effort": …}``) and a reader must never
        reach what the next call sends.
        """
        return copy.deepcopy(self._default_params)

    def bind_timeout_scale(self, scale: float) -> None:
        """How much of its fitted generation budget this adapter's next calls get (issue #589).

        The `_timeouts.bind_scale` capability: ``1.0`` is the fit itself, and the one retry a
        timeout earns binds `_timeouts.TIMEOUT_RETRY_SCALE`. Sticky until the next bind.
        """
        self._timeout_scale = max(1.0, float(scale))

    def _apply_timeout(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None) -> None:
        """Fit this call's budget and set it on the SDK's own ``httpx`` client (issue #589).

        A client double with no ``httpx`` client underneath keeps whatever it has, and
        `last_timeout` stays ``None`` rather than claiming a budget nothing applied.
        """
        budget = call_timeout(
            request_chars(messages, tools),
            output_tokens=output_cap(self._default_params),
            scale=self._timeout_scale,
            fixed=self._fixed_timeout,
        )
        self.last_timeout = budget.generation if apply_timeout(self._client, budget) else None

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> Message:
        """Run one model turn through the SDK and return the assistant's reply."""
        self._apply_timeout(messages, tools)
        payload: dict[str, Any] = dict(self._default_params)
        payload["model"] = self.model
        payload["messages"] = [chat_message_to_wire(m) for m in messages]
        # Server-side built-ins (web_search) lead the tools array, then the custom function tools —
        # the same order the OpenAI Responses adapter uses. OpenRouter runs the server tools itself
        # and returns the model's answer already grounded, with url_citation annotations.
        wire_tools = list(self._server_tools)
        if tools:
            wire_tools.extend(chat_tool_to_wire(t) for t in tools)
        if wire_tools:
            payload["tools"] = wire_tools
        # Never set ``stream``: this adapter is non-streaming by contract, and a truthy ``stream``
        # would change ``chat.send``'s return type from ``ChatResult`` to an event stream.
        with llm_attempt(provider=self.provider, model=self.model):
            started = time.monotonic()
            with self._mapped_errors():
                response = self._client.chat.send(http_headers=ROUTING_METADATA_HEADER, **payload)
            data = response.model_dump()
            usage = data.get("usage")
            # Remember what we just logged: the context budget triggers on the *provider's* count, so
            # the same usage read that writes the log line feeds the compaction decision (issue #276).
            self.last_tokens_in = token_counts(usage).get("tokens_in")
            reason = finish_reason(data)
            # And why it stopped, for the one reader that judges whether the turn *finished*
            # (issue #490): the same `finish_reason` this line already hands `log_llm_call`, kept where
            # the engine can reach it without a `capture_llm_call` around every brain call.
            self.last_finish_reason = reason
            seconds = time.monotonic() - started
            self._restore_annotations(data)
            # Read the turn before the line is written, so the one billed line says whether it could be
            # read (issue #782): an unreadable answer is `outcome=fallback reason=invalid_response`.
            reply, unreadable = read_answer(
                lambda: message_from_chat(data),
                data,
                usage=usage,
                cap=output_cap(self._default_params),
            )
            log_answered_call(
                unreadable,
                provider=self.provider,
                model=self.model,
                seconds=seconds,
                usage=usage,
                # OpenRouter is a router, so ``provider=openrouter`` names who *dispatched* the call,
                # never who *served* it — and the two matter differently (a model id fans out to
                # endpoints spanning 10× in context ceiling and 5.4× in price). The serving endpoint is
                # read from the routing metadata this call asked for, which the typed ``ChatResult``
                # *does* model — so, unlike the citations, it needs no raw body (issue #280).
                endpoint=serving_endpoint(data),
                # The dollar figure is OpenRouter's own (``usage.cost``), not harness arithmetic.
                cost=reported_cost(usage),
                # Not for the line — recorded for a `capture_llm_call` caller judging whether the answer
                # it got back is whole (issue #488).
                finish_reason=reason,
                # OpenRouter's generation id (``gen-…``), the id its feedback and refund path asks for
                # (issue #634). The body's ``id`` equals the ``X-Generation-Id`` header on a success.
                generation_id=generation_id(data),
            )
            # The web searches OpenRouter ran for the call (its ``openrouter:web_search`` server tool),
            # one `tool end` line beside the call's `llm end` line (issue #758). OpenRouter names no call and
            # states the searches' fee only inside ``usage.cost``, so the line carries the count alone.
            searches = routed_web_searches(usage)
            log_server_tools(
                {"web_search": ServerToolTally(count=searches)} if searches else {},
                provider=self.provider,
                model=self.model,
                generation_id=generation_id(data),
            )
            if unreadable is not None:
                raise unreadable
        if reply.tool_calls:  # type: ignore[union-attr]
            reply.reasoning = self._reasoning_to_keep(data)  # type: ignore[union-attr]
        return reply  # type: ignore[return-value]

    def _reasoning_to_keep(self, data: Mapping[str, Any]) -> dict[str, Any] | None:
        """What to send back with this reply's tool results, read from the raw body (issue #839).

        The raw body, because it is the vendor's own bytes. The SDK's dump is the check on them:
        ``chat.send`` validates its messages against the same typed models, drops a field they do
        not name, and raises on a block type they do not know, so blocks that differ from their
        dump could not be sent unchanged, or at all. OpenRouter requires them unchanged, so those
        are not sent, and the plain ``reasoning`` string is what goes back instead.
        """
        raw = chat_response_message(self._capture.last)
        blocks = raw.get("reasoning_details")
        if blocks and blocks != chat_response_message(data).get("reasoning_details"):
            _log.warning(
                "The openrouter SDK cannot send %s's reasoning blocks back unchanged; "
                "this tool turn resumes with its plain reasoning only.",
                self.model,
            )
            raw = {"reasoning": raw.get("reasoning")}
        return reasoning_to_send_back(raw)

    def context_limit(self) -> int | None:
        """The **honest** context ceiling behind a router — not the model object's best case (#276).

        A router is not a server, and this is where that distinction has teeth. OpenRouter's *model*
        object advertises the best case across every endpoint it fronts: it says ``z-ai/glm-5.2`` has
        1,048,576 tokens while its endpoints actually range **101,376 → 1,048,576** (verified live).
        Reporting that number bare would be reporting a ceiling no individual request is promised.

        So the limit is computed from the live per-endpoint data, and three facts decide it:

        - **OpenRouter filters endpoints by required context at routing time** (verified empirically),
          so a request too large for the small endpoints is never dispatched to one. The wall a
          request actually meets is therefore the *largest* endpoint that can serve it — which is why
          taking the maximum is the honest answer here and would be a lie without that routing
          behavior. This reasoning is the reason the number is trustworthy; do not delete it.
        - **A dead endpoint's ceiling is not a ceiling.** ``status`` is not decorative: in today's
          live pool two endpoints sit at ``status: -5`` with 0% uptime. Only endpoints OpenRouter
          will actually route to are counted.
        - **``max_prompt_tokens`` beats ``context_length`` where an endpoint sets it** — it is the
          tighter promise about the *prompt* specifically, which is the half we are budgeting.
        - **An endpoint the operator's routing pin excludes is not in the pool** (issue #372). A
          `provider` preference in ``model_params.json`` is the operator *narrowing* who may serve
          the call, so the wall the request meets is the largest endpoint **still allowed** — read
          from their own declaration (`_pinned_slugs`), never from a table of this repo's own.

        Reading the pin is what lets the context budget see an operator's routing choice at all.
        Without it the pool's best case is reported no matter how narrowly routing is pinned, and an
        agent pinned to a small endpoint sits *above* its real ceiling while believing it has
        headroom — the silent walk out of the compaction guarantee that `CLAUDE.md` → Context
        Discipline spells out as an inequality. `HARNESS_MAX_CONTEXT_TOKENS` remains the answer for
        an operator who wants a *tighter* budget than the ceiling for cost reasons, which is a
        policy choice and deliberately not the harness's to make.

        ``None`` on any failure (or a model id without the ``author/slug`` shape the endpoints API
        needs) — the budget then falls to its conservative floor. Also ``None`` when a pin allows
        nothing the live pool offers: OpenRouter would fail that request itself, and the budget is
        not the right place to discover it. A WARNING names the pin, because a floor nobody asked
        for compacts a healthy transcript early and nothing else says so (issue #840). An unpinned
        pool with nothing live says nothing here: that is OpenRouter's outage, not a setting.
        """
        author, _, slug = self.model.partition("/")
        # An OpenRouter model id may carry a routing **variant** — ``z-ai/glm-5.2:free``,
        # ``:nitro``, ``:floor`` — which selects how the request is routed, not a different model.
        # The endpoints API keys on the bare slug, so the suffix must come off or the lookup 404s and
        # a 1 M-context model silently falls back to the 128 K floor, compacting ~8× too early.
        slug = slug.partition(":")[0]
        if not author or not slug:
            return None
        try:
            response = self._client.endpoints.list(
                author=author, slug=slug, timeout_ms=int(METADATA_TIMEOUT * 1000)
            )
        except Exception as exc:  # noqa: BLE001 - degrade to the floor; never break a wake
            _log.warning("Could not read %s's context limit from OpenRouter: %s", self.model, exc)
            return None
        required, denied = _pinned_slugs(self._default_params.get("provider"))
        endpoints = getattr(getattr(response, "data", None), "endpoints", None) or ()
        pool = [endpoint for endpoint in endpoints if _routable(endpoint, required, denied)]
        ceilings = [ceiling for ceiling in map(_endpoint_ceiling, pool) if ceiling is not None]
        if endpoints and not ceilings and (required or denied):
            _log.warning(
                "The OpenRouter routing pin of %s leaves none of its %d endpoints able to serve a "
                "request (required: %s; denied: %s), so its context limit is unknown.",
                self.model,
                len(endpoints),
                [sorted(slugs) for slugs in required],
                sorted(denied),
            )
        return max(ceilings, default=None)

    def supports_vision(self) -> bool | None:
        """Whether this model accepts image input — read from OpenRouter's own model metadata (#228).

        The asset-wake reads this before showing a peer's posted image to the model: a text-only
        model (e.g. ``z-ai/glm-5.2``, ``input_modalities: ["text"]``) has the image swapped for its
        text description instead of being shipped pixels its endpoint would 404 on (*"No endpoints
        found that support image input"*). The answer is authoritative and structured — the same
        ``architecture.input_modalities`` field OpenRouter serves for every model — never a heuristic
        on an error body.

        ``None`` is *unknown* (a network/API failure, an unparseable response, or a model id without
        the ``author/slug`` shape the models API needs), and the gate fails open on it — a metadata
        hiccup shows the image rather than withholding it. Memoized once known, so a quiet or a
        vision-capable agent pays for this at most once per process; an inconclusive read leaves the
        memo ``None`` and simply retries next time.
        """
        if self._sees_images is None:
            self._sees_images = self._modality("image")
        return self._sees_images

    def supports_video(self) -> bool | None:
        """Whether this model accepts **video** input — the same metadata, a different modality (#471).

        Read from the identical ``architecture.input_modalities`` field `supports_vision` reads
        (the SDK's ``InputModality`` literal already includes ``"video"``), so a model that
        declares video gets the clip itself and one that declares only images gets sampled frames.

        ``None`` is *unknown* — and unlike vision, unknown means **frames**, not video: the gate
        above this (`_assets.model_sees_video`) fails closed, because a video part on a model
        without video input is a hard 400 while the frames tier always works. Memoized, and an
        inconclusive read simply retries next time.
        """
        if self._sees_video is None:
            self._sees_video = self._modality("video")
        return self._sees_video

    def _modality(self, modality: str) -> bool | None:
        """Whether the model declares `modality` as an input, or ``None`` on any failure.

        One HTTP read per call; the *callers* memoize, one memo per modality. Sharing a single
        cached response between them would couple two answers that are independently unknown —
        a read that failed for vision would then also decide video, permanently.

        The routing ``:variant`` suffix is stripped exactly as `context_limit` does — the models API
        keys on the bare ``author/slug`` and would 404 on ``z-ai/glm-5.2:free``, silently reading a
        real model as unknown.
        """
        author, _, slug = self.model.partition("/")
        slug = slug.partition(":")[0]
        if not author or not slug:
            return None
        try:
            response = self._client.models.get(
                author=author, slug=slug, timeout_ms=int(METADATA_TIMEOUT * 1000)
            )
        except Exception as exc:  # noqa: BLE001 - a metadata read must never break a wake
            _log.warning(
                "Could not read %s's %s capability from OpenRouter: %s", self.model, modality, exc
            )
            return None
        architecture = getattr(getattr(response, "data", None), "architecture", None)
        modalities = getattr(architecture, "input_modalities", None)
        if not modalities:
            return None  # the field was absent or empty — treat as unknown, not "no"
        return modality in {str(m).lower() for m in modalities}

    def _restore_annotations(self, data: dict[str, Any]) -> None:
        """Graft the web-search ``url_citation`` annotations back onto the SDK's model_dump.

        The SDK's typed ``ChatResult`` has no ``annotations`` field, so it silently drops the
        web-search citations from the body before the harness sees them. `message_from_chat`
        footers ``url_citation`` annotations exactly as the Responses surface does — so, keyed by
        choice index, this copies the annotations from the captured *raw* body onto each dumped
        message, lighting up that one shared citation path. No raw body (an unwatchable client
        double) or no annotations → ``data`` is untouched and the reply is un-footered but correct.
        """
        raw = self._capture.last
        if not isinstance(raw, Mapping):
            return
        raw_choices = raw.get("choices")
        if not isinstance(raw_choices, list):
            return
        for i, choice in enumerate(data.get("choices") or []):
            if i >= len(raw_choices):
                break
            raw_choice = raw_choices[i]
            raw_message = raw_choice.get("message") if isinstance(raw_choice, Mapping) else None
            annotations = (
                raw_message.get("annotations") if isinstance(raw_message, Mapping) else None
            )
            message = choice.get("message") if isinstance(choice, Mapping) else None
            if annotations and isinstance(message, dict):
                message["annotations"] = annotations

    # --- SDK exceptions → the harness provider error hierarchy ----------------

    def _mapped_errors(self):
        """A context manager mapping ``openrouter`` SDK exceptions onto the harness typed errors.

        The engine and tools catch `ProviderConnectionError` / `ProviderAPIError` and its
        subclasses, so the SDK's own exception zoo is normalized here, once, into that contract.
        """
        return _ErrorMapper(self._openrouter)

    def close(self) -> None:
        """Best-effort close of the SDK's underlying httpx client.

        The ``openrouter`` SDK exposes no public ``close()`` — a ``weakref.finalize`` closes the
        httpx clients when the SDK is collected. We still close the sync client explicitly when we
        built it (it lives at ``sdk.sdk_configuration.client``) so a long-lived process reclaims
        the socket promptly; the finalizer remains the backstop. Guarded so an injected fake
        client (a test double without the attribute) never raises here.
        """
        config = getattr(self._client, "sdk_configuration", None)
        http_client = getattr(config, "client", None)
        close = getattr(http_client, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> OpenRouterProvider:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _ErrorMapper:
    """Translate ``openrouter`` SDK exceptions into the harness `ProviderError` hierarchy.

    The SDK raises `openrouter.errors.OpenRouterError` (its base, carrying ``.status_code``,
    ``.body``, ``.headers``) for an HTTP error response, `NoResponseError` when nothing came back,
    and lets raw ``httpx`` transport exceptions propagate. An **unexpected-keyword-argument**
    `TypeError` from the ``chat.send(**payload)`` splat means an operator put a key in
    ``model_params.json`` that the typed, no-``**kwargs`` ``chat.send`` does not accept — turned
    here into an actionable error naming the file, not a bare ``TypeError`` from inside a wake. Any
    *other* ``TypeError`` (a genuine bug in message/tool marshalling deep in the SDK) is left to
    propagate unchanged, so it is never misattributed to a possibly-empty model-params file.
    """

    def __init__(self, openrouter) -> None:
        self._openrouter = openrouter

    def __enter__(self) -> _ErrorMapper:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is None:
            return False
        errors = self._openrouter.errors
        # OpenRouter names every response in a header, a refusal included (issue #634): the one id
        # a 429 or a 5xx carries, and the one a body that would not parse still carries.
        generation = generation_id_header(getattr(exc, "headers", None))
        if isinstance(exc, errors.ResponseValidationError):
            # A 200 whose body the SDK's typed ChatResult could not parse — the truncated /
            # EOF-mid-JSON class (issue #259). It is a `ResponseValidationError` (an
            # OpenRouterError subclass) but *transient*, so it maps to the retryable
            # `ProviderResponseError`, not a permanent one; the engine re-requests it. Checked
            # before the generic OpenRouterError branch below, which it subclasses.
            raise stamp_generation_id(ProviderResponseError(str(exc)), generation) from exc
        if isinstance(exc, errors.OpenRouterError):
            raise stamp_generation_id(_from_status_error(exc), generation) from exc
        if isinstance(exc, errors.NoResponseError):
            raise ProviderConnectionError(f"Could not reach OpenRouter: {exc}") from exc
        if isinstance(exc, httpx.TimeoutException):
            # The call ran out of time — to connect, or (the shape of issue #589) to answer. Typed
            # here, where it is known, because a timeout is retried differently from every other
            # transport failure: once, with a larger budget, never into the same wall again.
            raise ProviderTimeoutError(f"OpenRouter did not answer in time: {exc}") from exc
        if isinstance(exc, httpx.RequestError):
            # A transport failure: DNS/TCP/TLS, or the connection dropping mid-response. Chained
            # with ``from exc`` deliberately, so the cause is on the record.
            raise ProviderConnectionError(f"Could not reach OpenRouter: {exc}") from exc
        if isinstance(exc, TypeError) and "unexpected keyword argument" in str(exc):
            # ``chat.send`` is typed with no ``**kwargs``; an unknown key came from model_params.
            # Only the unexpected-keyword-argument TypeError is ours to reframe — any other
            # TypeError (an SDK marshalling bug) propagates so it is not blamed on model_params.
            raise ProviderError(
                f"A key in model_params.json was not accepted by the openrouter SDK's "
                f"chat.send: {exc}. Its parameters are a typed set (temperature, max_tokens, "
                "reasoning, reasoning_effort, top_p, …); remove the offending key."
            ) from exc
        return False  # not an SDK/transport error — let it propagate unchanged


def _slug_set(value: Any) -> frozenset[str]:
    """A routing-preference list read as a set of comparable slugs — empty for anything else.

    A bare ``str`` is rejected rather than iterated: ``only: "streamlake"`` is a plausible operator
    typo, and treating it as a sequence would turn it into a set of single characters that matches
    no endpoint — narrowing the pool to nothing on a typo. Slugs are compared casefolded so an
    operator who writes ``"StreamLake"`` is read the same way OpenRouter reads it.
    """
    if isinstance(value, str) or not isinstance(value, Sequence):
        return frozenset()
    return frozenset(
        item.strip().casefold() for item in value if isinstance(item, str) and item.strip()
    )


def _pinned_slugs(routing: Any) -> tuple[tuple[frozenset[str], ...], frozenset[str]]:
    """An operator's ``provider`` preferences as (each restriction an endpoint must meet, denied).

    Only the keys that genuinely **narrow** who may serve the call are read, and each is read for
    what OpenRouter does with it:

    - ``only`` restricts the pool outright, whatever ``allow_fallbacks`` says.
    - ``order`` restricts it **only** alongside ``allow_fallbacks: false``. On its own it is a
      *preference*: OpenRouter tries the listed endpoints first and then falls through to the rest,
      so the pool — and the ceiling a request can meet — is still the whole pool. Reading ``order``
      as a restriction would under-report the ceiling for the common case and compact early.
    - **Both together intersect**, since each is a restriction in its own right: ``only`` bounds the
      candidates and a no-fallback ``order`` bounds them again. Taking ``only`` alone there would
      report a ceiling from an endpoint the request can never actually reach. They intersect over
      the **endpoints they name**, never over their spellings, which is why each is kept whole:
      ``only: ["moonshotai"]`` and ``order: ["moonshotai/mxfp4"]`` share no string and one endpoint.
    - ``ignore`` removes endpoints, and it narrows whether or not anything else is set.

    ``sort``, ``quantizations``, ``max_price``, ``data_collection``, ``require_parameters`` and the
    rest also shape routing, and are deliberately **not** read: this endpoint list cannot be
    filtered on them honestly, and a guess would be a table of assumptions about a vendor's routing
    — the thing this adapter refuses to keep (see `cache_mode` on why declarations are verified, not
    inferred). Unread preferences leave the pool wide, which is the safe direction (`_routable`).
    """
    if not isinstance(routing, Mapping):
        return (), frozenset()
    required: list[frozenset[str]] = []
    if only := _slug_set(routing.get("only")):
        required.append(only)
    if routing.get("allow_fallbacks") is False and (order := _slug_set(routing.get("order"))):
        required.append(order)
    return tuple(required), _slug_set(routing.get("ignore"))


#: The two spellings OpenRouter accepts for the priority tier, whatever the provider calls it.
_PRIORITY_ALIASES = frozenset({"fast", "priority"})


def _endpoint_tag(endpoint: Any) -> str | None:
    """The endpoint's full **routing tag**, compared casefolded, or ``None`` if it has none.

    The tag is what an operator's ``only``/``order``/``ignore`` entries are matched against
    (`_slug_names`). ``provider_name`` is **not** usable for it: the transform is not mechanical
    (``"Sail Research"`` → ``sail-research``, but ``"AtlasCloud"`` → ``atlas-cloud`` and
    ``"Io Net"`` → ``io-net``), so deriving a slug from it would silently drop the wrong endpoints —
    and silently dropping the *largest* one is a ceiling too low, compacting a healthy transcript
    away.

    ``tag`` is a **required** field of the SDK's typed endpoint model, so it cannot go quietly
    missing: a payload without it fails response validation and `context_limit` already degrades to
    the conservative floor with a warning. The ``None`` here is for a duck-typed endpoint object
    (a test double), read by ``getattr`` exactly as defensively as every other field in this module.
    """
    tag = getattr(endpoint, "tag", None)
    if not isinstance(tag, str):
        return None
    return tag.strip().casefold() or None


def _slug_names(slug: str, tag: str, *, priority: bool) -> bool:
    """Whether one routing entry names the endpoint carrying ``tag``, as OpenRouter reads it.

    A tag is ``provider[/variant][/region][/tier]``, and an entry matches on **whole segments**: the
    tag itself, or any leading run of its segments. Tier endpoints are no exception, whatever the
    guide's *"dropping the tier never matches a tier endpoint"* suggests. Measured against
    ``moonshotai/kimi-k3.1-pro`` on 2026-11-09, reading ``service_tier`` off each generation:
    ``only: ["moonshotai"]`` beside ``ignore: ["moonshotai/mxfp4"]`` and ``only: ["inference-net/us"]``
    were each served by a priority endpoint, and ``ignore: ["moonshotai"]`` removed
    ``moonshotai/highspeed``. The guide's exception is for tiers outside the default pool, which an
    open-weight model's priority endpoints are not; admitting such a tier through an ``only`` entry
    can only make a ceiling too high, the safe direction (`_routable`).

    ``fast`` and ``priority`` are one alias for the priority tier however the provider spells it,
    and they span regions: ``moonshotai/priority`` was served by ``moonshotai/highspeed``, and
    ``inference-net/fast`` selects both ``inference-net/fast`` and ``inference-net/us/fast``
    (``routing_funnel`` of a refused request, the same day). So on an endpoint selling that tier
    (``priority``), what precedes the alias is matched against what precedes the tag's last segment.
    """
    if _leads(slug, tag):
        return True
    stem, _, tier = slug.rpartition("/")
    if not (priority and stem and tier in _PRIORITY_ALIASES):
        return False
    return _leads(stem, tag.rpartition("/")[0])


def _leads(entry: str, tag: str) -> bool:
    """Whether ``entry`` is ``tag`` itself or a leading run of its whole segments."""
    return tag == entry or tag.startswith(f"{entry}/")


def _routable(endpoint: Any, required: tuple[frozenset[str], ...], denied: frozenset[str]) -> bool:
    """Whether the operator's routing preferences still let this endpoint serve a request.

    An endpoint whose tag cannot be read stays **in** the pool, and the asymmetry is the reason:
    a ceiling reported too *high* degrades into the over-length rescue — the request 400s, the
    session compacts and retries, and the failure is visible and self-healing; a ceiling too *low*
    compacts a healthy transcript away early, permanently, and says nothing. Between an honest
    degradation and a silent loss of the conversation, this errs toward keeping the conversation.
    """
    if not required and not denied:
        return True
    tag = _endpoint_tag(endpoint)
    if tag is None:
        return True
    priority = getattr(endpoint, "service_tier", None) == "priority"

    def named(slugs: frozenset[str]) -> bool:
        return any(_slug_names(slug, tag, priority=priority) for slug in slugs)

    return all(named(slugs) for slugs in required) and not named(denied)


def _endpoint_ceiling(endpoint: Any) -> int | None:
    """One serving endpoint's real prompt ceiling, or ``None`` if it cannot serve a request at all.

    A **negative ``status``** means OpenRouter has taken the endpoint out of rotation (deprioritized
    or dead — the live pool has some at ``-5``, sitting at 0% uptime), so its ceiling is not one any
    request can reach and it must not raise the number we report. ``max_prompt_tokens``, where it is
    set, is a tighter promise about the prompt than ``context_length`` and wins.
    """
    status = getattr(endpoint, "status", 0)
    if isinstance(status, (int, float)) and not isinstance(status, bool) and status < 0:
        return None
    ceiling = getattr(endpoint, "context_length", None)
    if isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling <= 0:
        return None
    prompt_cap = getattr(endpoint, "max_prompt_tokens", None)
    if not isinstance(prompt_cap, bool) and isinstance(prompt_cap, int) and prompt_cap > 0:
        return min(ceiling, prompt_cap)
    return ceiling


def _from_status_error(exc) -> ProviderError:
    """An ``openrouter.errors.OpenRouterError`` mapped to the right typed `ProviderError`.

    Most subclasses carry a real HTTP error status (401/403/429/5xx) → the matching
    `ProviderAPIError`. The `ResponseValidationError` case (a 200 whose body failed to parse) is
    intercepted earlier by `_ErrorMapper` and mapped to the retryable `ProviderResponseError`, so
    it never reaches here. Any *other* status-less or sub-400 OpenRouterError is still surfaced as
    a plain `ProviderError` rather than a `ProviderAPIError` stamped with a misleading status like
    200 (or a fabricated 0): it *is* a provider failure, just not an HTTP-status one.
    """
    status = getattr(exc, "status_code", None) or 0
    body = getattr(exc, "body", "") or ""
    message = getattr(exc, "message", None) or str(exc)
    if status < 400:
        return ProviderError(message)
    # The vendor's own account of the fault, parsed once, here — the boundary of the vendor that
    # wrote it (issue #506). Every constructed error below carries it, so the retry policy and the
    # fallback line read attributes rather than re-deriving JSON at three call sites.
    told = _diagnostics(exc, body)
    if status in (400, 413) and is_context_overflow(f"{message} {body}"):
        # The wall (issue #276): the transcript outgrew the serving endpoint's context window.
        # Deterministic, so it is classed apart from every other 400 — the session compacts and
        # retries the turn once instead of failing identically on every wake until a human intervenes.
        return ProviderContextLengthError(message, status_code=status, body=body, **told)
    if status in (401, 403):
        return ProviderAuthError(
            f"OpenRouter rejected the API key (HTTP {status}).",
            status_code=status,
            body=body,
            **told,
        )
    if status == 402:
        # OpenRouter signals **insufficient credits** with a distinct HTTP 402 Payment Required —
        # unlike OpenAI, it does not overload 429 for it. This is the account-blocked class: it heals
        # only when a human funds the account, so the wake reports it and debounces rather than
        # retrying a request that will fail identically until then (issue #336).
        return ProviderBillingError(message, status_code=status, body=body, **told)
    if status == 429:
        return ProviderRateLimitError(
            "OpenRouter rate-limited the request (HTTP 429).",
            status_code=status,
            body=body,
            **told,
        )
    if status == 413:
        # A 413 that is not a context overflow (checked above): the request body was too large.
        # Deterministic and file-shaped — reported once, never retried, never modified (issue #336).
        return ProviderPayloadTooLargeError(message, status_code=status, body=body, **told)
    if status == 504:
        # A deadline ran out — OpenRouter's or the upstream's, never the budget the harness fitted —
        # so it is a timeout on every vendor (issue #759): one retry with more time, which a router
        # may also route elsewhere, never three re-sends into the same wall (issue #589). The
        # router's own account of the failure rides it, as it rides every other refusal.
        return ProviderTimeoutError(
            f"OpenRouter's deadline ran out (HTTP 504): {message}",
            status_code=status,
            body=body,
            vendor_deadline=True,
            **told,
        )
    if status >= 500:
        # OpenRouter (or the upstream it routed to) fell over on its own side — transient, so the
        # engine re-requests it (issue #284). It matters *most* here: this adapter disables the SDK's
        # own retry (its Speakeasy default backs off for up to an hour and would hang a wake), so
        # before this class existed a 5xx was simply fatal on OpenRouter while the `openai` SDK
        # quietly retried the identical fault. Same failure, opposite outcome, decided by nobody.
        return ProviderServerError(
            f"OpenRouter failed on its own side (HTTP {status}).",
            status_code=status,
            body=body,
            **told,
        )
    # Carry OpenRouter's own message + body so a caller can relay the true cause — and so a generic
    # malformed-request 400/422 **propagates** rather than being reported: it is almost always a
    # fixable harness/config defect, not a permanent property of the peer's content, and marking the
    # peer's message handled would lose it the moment the config is fixed (issue #336; CLAUDE.md →
    # Provider Capabilities, "a bad model_params.json key propagates on the first raise").
    return ProviderAPIError(message, status_code=status, body=body, **told)


def _retry_after(exc) -> float | None:
    """The ``Retry-After`` seconds hinted on a 429, from the SDK error's ``.headers``, if numeric."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _diagnostics(exc, body: Any) -> dict[str, Any]:
    """What OpenRouter itself said about this failure, as `ProviderAPIError` kwargs (issue #506).

    **Kwargs, not log fields** — the constructor's spelling, which is the vendor's own
    (``openrouter_metadata.attempt`` / ``.attempts``). `basecradle_harness._retry.diagnostics` is the
    other half of the pair: it reads these back off the exception and writes them under the same names,
    ``routing_attempt=`` and ``routing_attempts=``, because on the line OpenRouter's tries inside one
    attempt have to be told apart from the harness's own ``attempt=1/3`` counter, and ``attempts`` is
    the contract's count of the line's own tries, never a list (`telemetry/contract.md` → Fields).

    Three facts live in the error body and one in the headers, and every one of them was being
    thrown away: the four live rerank fallbacks of 2026-09-16 all logged the adapter's own fixed
    sentence — *"OpenRouter rate-limited the request (HTTP 429)."* — which names nobody. A 429 on a
    paid model is the **upstream** limiting or at capacity (OpenRouter's own 429s are free-model
    caps and DDoS protection), and OpenRouter excludes 429s from its published provider-uptime
    statistics. So the log line is the only place the offending endpoint can ever be seen, and
    without this nobody could say which of ``baseten, coreweave, parasail, modal`` refused.

    Parsed **defensively at every hop**, because this is the failure path: a body that is not the
    shape we expect must cost the diagnostics and never turn a rate limit into a ``TypeError``
    inside a wake. Every field independently degrades to ``None``, which `kv` omits.

    ``openrouter_metadata`` rides an error response only because the request already asks for it on
    every call (`ROUTING_METADATA_HEADER`, issue #280) — it is the same block, in the same shape, as
    on a success. OpenRouter documents it as omitted on a 500 along with ``provider_code``, so a
    server error legitimately yields nothing here.
    """
    payload = _error_payload(body)
    error = payload.get("error")
    metadata = error.get("metadata") if isinstance(error, Mapping) else None
    code = metadata.get("provider_code") if isinstance(metadata, Mapping) else None
    routing = payload.get("openrouter_metadata")
    routing = routing if isinstance(routing, Mapping) else {}
    attempt = routing.get("attempt")
    return {
        "retry_after": _retry_after(exc),
        # A vendor code can be a number (an upstream's own HTTP status) as easily as a word.
        "provider_code": None if code is None else str(code),
        # ``0`` is the *meaningful* value here — "the router reached no provider at all" — so this
        # is an explicit type check and never a truthiness test.
        "routing_attempt": attempt
        if isinstance(attempt, int) and not isinstance(attempt, bool)
        else None,
        "routing_attempts": _routing_attempts(routing.get("attempts")),
    }


def _error_payload(body: Any) -> Mapping[str, Any]:
    """An SDK error's ``.body`` as a mapping — it may arrive already parsed, or as raw text."""
    if isinstance(body, Mapping):
        return body
    if isinstance(body, (str, bytes)) and body:
        try:
            parsed = json.loads(body)
        except (ValueError, TypeError):
            return {}
        if isinstance(parsed, Mapping):
            return parsed
    return {}


def _routing_attempts(attempts: Any) -> str | None:
    """``openrouter_metadata.attempts`` as one compact ``provider:status`` token, or ``None``.

    Rendered here, at the vendor boundary, rather than carried as structure: nothing downstream
    computes on it — it is a breadcrumb naming who was tried and what each one answered — and one
    rendering means the retry line and the final fallback line cannot spell it two ways.

    The provider name is written **exactly as OpenRouter wrote it**, never slugified. This module
    already carries the reason (`_endpoint_tag`): the name→slug transform is not mechanical
    (*"AtlasCloud"* → ``atlas-cloud``, *"Io Net"* → ``io-net``), so a derived slug would be a
    plausible-looking fabrication. A name holding a space simply makes `kv` quote the value, exactly
    as it already does for ``endpoint=``.
    """
    if not isinstance(attempts, Sequence) or isinstance(attempts, (str, bytes)) or not attempts:
        return None
    rendered = []
    for attempt in attempts:
        if not isinstance(attempt, Mapping):
            continue
        name = attempt.get("provider")
        status = attempt.get("status")
        name = str(name).strip() if isinstance(name, str) and name.strip() else "?"
        rendered.append(f"{name}:{status if isinstance(status, int) else '?'}")
    return ",".join(rendered) or None
