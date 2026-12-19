"""The native xAI adapter — `grok` over the official ``xai-sdk`` (gRPC), issue #165.

The second `Provider` adapter (after `basecradle_harness._openai.OpenAIProvider`), and the first
that is **not** OpenAI-wire: it reaches grok through xAI's own first-party SDK (`xai-sdk` on PyPI,
``xai-org/xai-sdk-python``), a **gRPC** client — no OpenAI-compatibility shim, no harness-owned
HTTP. Selected by ``AI_SDK=xai-sdk`` (the package name), it is the Grok agents' end-state brain
(issue #165); ``AI_SDK=openai`` pointed at ``api.x.ai`` remains a fully supported alternative cell
(issue #163).

Single native surface
---------------------
The native SDK speaks **one** wire (its gRPC chat service), so this adapter declares a single
`SURFACES` / `DEFAULT_SURFACE` and ``AI_SDK_SURFACE`` is left unset for it — a value other than
the native surface is rejected by `basecradle_harness._basecradle._resolve_surface`.

Brain only — tools are per-agent
--------------------------------
This adapter is the **chat brain** (the `Provider` contract: chat + tool calling). Live Search is
wired here, server-side, when the agent has opted its search built-ins in (issue #168): the
``web_search`` / ``x_search`` built-in names become xAI **Agent Tool** entries
(`xai_sdk.tools.web_search()` / `x_search()`) appended to the request's ``tools`` list, and grok
autonomously runs the search server-side and returns sourced answers with citations. (This replaced
the deprecated native ``SearchParameters`` path — the live gRPC endpoint now rejects it with
``UNIMPLEMENTED: Live search is deprecated`` — issue #171.) grok runs that whole agentic loop
*inside one gRPC turn* and then surfaces **every** tool call it made — the already-executed
server-side ones included — in ``Response.tool_calls``, each tagged by a ``ToolCallType``; the
adapter drops the server-side calls (`_is_client_side`) so they are never re-dispatched to the
harness function registry as bogus ``no tool named`` bounces (issue #183). The grok
**media** tools (`grok_generate_image` / `grok_generate_video`) stay their own per-agent
`PlatformTool`s over httpx (`basecradle_harness._grok`) — independent of the chat SDK, and granted
only by opt-in. Exposing a capability is never granting it to an agent.

One refused tool schema costs that tool, never the wake (issue #496)
--------------------------------------------------------------------
xAI validates a function tool's JSON Schema and demands an **object root**, which the other two
adapters' endpoints do not — so a schema an MCP server writes perfectly legally can be accepted by
OpenAI and OpenRouter and refused here, failing the *whole request*. `@briggs` died on every wake
that way. `_wire_tools` therefore normalizes each schema through
`basecradle_harness._schema.normalize_object_root` on the way to `chat_mod.tool`, and `_sample`
drops a tool xAI refuses **by name** and re-issues the identical turn with the rest. The
normalization lives here and nowhere else: every other adapter still sends a server's schema exactly
as it wrote it.

Cache affinity — ``x-grok-conv-id`` as gRPC metadata (issues #431, #433)
------------------------------------------------------------------------
xAI's prompt cache is **per-server**, so a repeated prefix only pays out when the next call lands on
the server that holds it. xAI's remedy is a stable conversation id, and their prompt-caching guide
spells it out per surface: the ``x-grok-conv-id`` HTTP header on Chat Completions,
``prompt_cache_key`` in the Responses body, and — for the gRPC API this adapter speaks — *"pass
``x-grok-conv-id`` as gRPC metadata to enable sticky routing for cache reuse."* The cost of sending
nothing was measured, not theorized: @briggs hit 0.2–18% on a byte-stable ~210 K-token prefix where
every other adapter was earning 92–99%.

**The near miss is worth writing down** (issue #433, found by the NOC as basecradle#512). Version
0.110.0 bound the key to ``chat.create(conversation_id=...)`` — which the SDK *accepts* and then
**never puts on the wire**: in ``xai-sdk`` 1.19.0 ``chat.create`` declares ``conversation_id`` as
its own keyword and hands it to the `Chat` **beside** the request settings rather than into them,
and its sole consumer there is the OpenTelemetry span attribute ``gen_ai.conversation.id``; no
request proto in the wheel carries such a field at all.
Every test passed, no log line changed, and the discount stayed unearned. **A key a Python
signature accepts is not a key on the wire** — which is why the tests for this stand up a real gRPC
server and read back the metadata the SDK actually sent (`tests/test_xai_sdk_wire.py`).

So the key now rides where xAI says to put it: gRPC **call metadata**, which is HTTP/2 headers by
another name. The one constraint the design has to absorb is that ``xai_sdk`` fixes that metadata
**per Client** — it is baked into the channel's ``_APIAuthPlugin`` (TLS) or ``AuthInterceptor``
(insecure) at construction, and the SDK's stub calls pass no per-call ``metadata=``. There is
therefore no per-call seam to reach, so the adapter **rebuilds its client when the bound
conversation changes** (`_bound_client`): cheap, because a gRPC channel connects lazily, and rare,
because every turn of a session binds the same key. `bind_conversation` takes the harness **session
id**; unbound, nothing is sent — never a fabricated value, which would read as a fresh conversation
to xAI on every call. The reasoning, and why OpenRouter's rejected session pin (issue #372) is the
opposite situation rather than a precedent against this, lives in `_caching`.

The full conversation is sent every call and the harness owns history; inside one turn, each reply
goes back as xAI returned it
-------------------------------------------------------------------------------------------------
xAI runs its server-side tools (web search, code execution) inside one call and returns only their
invocations, never what they found. A reply sent back as its text and client calls, as every later
step used to be, left the next step unable to see what the last one found, so it often ran the
code again, sometimes searched again, and once called the agent's own tool a second time
(measured on ``grok-4.7``, 2026-12-15, issue #1099: one harness step 1, then step 2 sent two ways
from it, 8 times; the harness's rendering re-ran code in 5, re-searched in 1, re-called the tool in
1; the raw response sent back, none in any).

xAI documents two ways to continue a conversation that mixed server-side and client-side tools:
``store_messages=True`` with ``previous_response_id``, which stores the conversation at xAI, and
``use_encrypted_content=True`` with the whole response appended, which stores nothing. This adapter
takes the second. Every call asks for ``use_encrypted_content``, and each reply's raw ``Response`` is
kept, never written down, until the conversation no longer holds that reply; the adapter lives one
wake, so nothing outlives it. A later call sends a kept reply back with the SDK's own
``chat.append(response)`` (carrying its encrypted reasoning and tool output) exactly when
everything before it renders as the input that reply was produced on and the reply itself renders
as it did; otherwise it is rendered as text and calls, as before. Both are compared as rendered,
because the rendering is what the harness can reproduce: a raw reply is sent only after the very
bytes its own call rendered before it. So compaction, an edited turn, a renamed call id, a new turn
(whose brief is spliced in afresh) or a later wake all fall back to the rendering. An operator's own
``store_messages`` or ``previous_response_id``, or a ``use_encrypted_content`` that is anything but
``true``, in ``model_params.json`` turns it off.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import time
from collections.abc import Sequence
from typing import Any

from basecradle_harness._caching import AUTOMATIC
from basecradle_harness._context import is_context_overflow, request_chars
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
    ProviderToolSchemaError,
)
from basecradle_harness._faults import (
    folded_http_status,
    is_out_of_funds,
    is_too_large,
    refused_tool_schema,
)
from basecradle_harness._messages import ImageContent, Message, ServerToolUse, ToolCall, ToolSpec
from basecradle_harness._observability import (
    ServerToolTally,
    finish_reason,
    generation_id,
    llm_attempt,
    log_answered_call,
    log_server_tools,
    read_answer,
    reasoning_apart,
    serving_endpoint,
    token_counts,
)
from basecradle_harness._openai_wire import NO_AUDIO_SURFACE, format_citations, tool_arguments
from basecradle_harness._schema import UnrepresentableSchema, normalize_object_root
from basecradle_harness._secret import Secret
from basecradle_harness._server_tools import record, summarize
from basecradle_harness._timeouts import call_timeout, output_cap

_log = logging.getLogger("basecradle_harness")

#: This adapter's single native (gRPC) surface — declared for the SDK-scoped surface contract
#: (issue #163); ``AI_SDK_SURFACE`` is left unset for a single-surface SDK.
SURFACES = ("native",)
DEFAULT_SURFACE = "native"
#: The endpoint vendor this adapter reaches — the native SDK talks only to xAI, so unlike the
#: `openai` adapter (which serves three) it is a class constant, not a constructor arg. It rides
#: the per-call log line as ``provider=xai``.
PROVIDER = "xai"

#: xAI's cache-affinity routing key, spelled the way their docs spell it for **this** surface
#: (issue #433): *"pass ``x-grok-conv-id`` as gRPC metadata to enable sticky routing for cache
#: reuse."* gRPC metadata *is* HTTP/2 headers, so this is the same header the REST surfaces take —
#: which is exactly why it belongs in the call's metadata and not in the request body, where the
#: 1.19.0 wheel has no field to put it in (see the module docstring).
CONVERSATION_METADATA_KEY = "x-grok-conv-id"


def _described(description: str, notes: Sequence[str]) -> str:
    """The function description, plus any constraint the schema rewrite could not express (#496).

    The notes go **here**, on the function description, and not into the schema's own
    ``description``: this is the one string every provider is guaranteed to put in front of the
    model, so a rule that left the schema stays somewhere the model actually reads. A schema that
    needed no rewrite produces no notes and this returns the description byte-for-byte — which is
    what keeps a well-formed tool's offer identical to what it was before this existed.
    """
    if not notes:
        return description
    return "\n\n".join([description, *notes]) if description else "\n\n".join(notes)


def _close_client(client: Any) -> None:
    """Release a client's gRPC channel, if it is the kind of client that has one to release.

    Duck-typed because an injected client (the test seam, a library caller's own) need not offer
    ``close`` at all — and **best-effort**, because closing is cleanup: a channel that refuses to
    close (a pending call, a library caller's own throwing ``close``) is a leaked socket, and
    letting that escape would turn a leaked socket into a dead wake.
    """
    close = getattr(client, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - cleanup; a failure to release must not fail the caller
        _log.warning("Could not close an xAI client's gRPC channel: %s", exc)


def _fits_grpc_metadata(value: str) -> bool:
    """Can `value` ride as an ASCII gRPC metadata value (issue #433)?

    grpc encodes a non-``-bin`` metadata value as an HTTP/2 header value and rejects anything
    outside printable ASCII. The check lives here, on the way *in*, so a session id that could
    never reach the wire is dropped at bind time instead of raising inside the model call.
    """
    return all(" " <= ch <= "~" for ch in value)


#: The channel options every ``xai_sdk`` client this adapter builds carries (issue #966): one, a gRPC
#: service config with no ``retryPolicy``, in place of the SDK's default one. That default retries
#: ``UNAVAILABLE`` up to five times, and gRPC core folds an HTTP ``429``, ``502``, ``503`` or ``504``
#: the endpoint **did answer** into ``UNAVAILABLE`` (issue #962), so one harness attempt reached the
#: vendor five times, a ``429`` was answered by sending the same request again at once, and a gateway
#: ``504`` was re-sent although the request may have run. Measured on loopback: five requests per
#: attempt before, one after. The harness's own retry (`_retry`) is the one policy for a model call;
#: gRPC's transparent retry, which fires only for a request that never left the client, is kept,
#: because it is not a policy and ``grpc.enable_retries`` stays on. Passed on every build, so the
#: client the adapter rebuilds for a new conversation or deadline (`_bound_client`) carries it too.
CHANNEL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("grpc.service_config", json.dumps({"methodConfig": [{"name": [{}]}]})),
)


def require_xai_sdk():
    """Import and return the ``xai_sdk`` package, or raise a clear "no LLM, by design" error.

    The core depends on **no** vendor SDK — an ``AI_SDK=xai-sdk`` agent installs the extra
    (``pip install 'basecradle-harness[xai-sdk]'``). With it absent the harness genuinely cannot
    reach a model, so this fails loud and actionable at provider construction rather than letting a
    bare ``ModuleNotFoundError`` surface from inside a wake.
    """
    try:
        import xai_sdk  # lazy: the core must import without the vendor SDK
        import xai_sdk.tools  # submodule (Agent Tools) is not auto-imported by __init__
    except ModuleNotFoundError as exc:  # pragma: no cover - exercised via monkeypatched import
        raise ProviderError(
            "The 'xai-sdk' SDK is not installed, so the harness has no way to reach a model "
            "(this is by design — the core depends on no vendor SDK). Install the SDK your "
            "agent's AI_SDK names: pip install 'basecradle-harness[xai-sdk]'."
        ) from exc
    return xai_sdk


class XaiSdkProvider:
    """A `Provider` backed by the official ``xai-sdk`` (gRPC) — grok, natively.

    Satisfies the `Provider` protocol — the engine cannot tell it from any other adapter — but
    every model call goes through the ``xai_sdk`` package, no harness-owned transport.

    Args:
        model: The grok model id (e.g. ``"grok-4.3"``).
        api_key: The xAI bearer token. Falls back to ``AI_API_KEY`` when omitted.
        api_host: The gRPC host. Defaults to the SDK's own (``api.x.ai``).
        timeout: A **fixed** generation deadline in seconds, overriding the fit — for a library
            caller that knows its calls. ``None`` (the default, and every deployment: the config
            layer owns this key) fits every call's deadline to its size and output cap
            (`basecradle_harness._timeouts`, issue #589) — where it used to leave the SDK's own
            27 minutes in force, one harness with two rules.
        builtin_tools: The server-side built-ins an agent has opted in — ``"web_search"`` /
            ``"x_search"`` (issue #168). They are translated to xAI **Agent Tool** entries
            (`xai_sdk.tools`) appended to the request's ``tools`` list so grok runs the search
            itself; a name that maps to no Agent Tool is ignored.
        client: An already-built ``xai_sdk.Client`` (or compatible). The seam tests inject a fake
            through, so the gRPC client is never constructed — and built when omitted.
        default_params: Extra keyword parameters passed to ``chat.create`` on every call (e.g.
            ``temperature=0.2``). ``model``, ``messages``, ``tools`` always take precedence — and so
            does ``conversation_id`` once something has bound one (`bind_conversation`). In a
            deployment an operator never reaches this: ``conversation_id`` is harness-owned, so
            `_basecradle._split_model_params` strips it out of ``model_params.json`` with a WARNING
            first — a single static value would pin every session on the box to one xAI server,
            defeating the affinity it looks like it is asking for. The precedence here is what keeps
            a library caller who passes one directly from silently overriding a bound session.
    """

    #: How xAI reaches its prompt cache (issue #277): **automatically**, with nothing on the wire —
    #: the proto reports the hit back as ``cached_prompt_text_tokens``, which is already on the
    #: per-call log line. The engine places no breakpoint. This adapter is direct-to-vendor, so
    #: unlike the router-fronting adapters it carries no routed-*model* caveat: xAI is the only
    #: endpoint it can reach, and grok's cache is automatic. It does carry a routed-*server* one —
    #: the cache is per-server, which `bind_conversation` addresses (issue #431).
    cache_mode = AUTOMATIC

    #: The ``AI_SDK`` this adapter is, and the one surface it speaks. Read with `provider`, `model`
    #: and `tuning` into the brief's ``brain`` part (issue #564).
    sdk = "xai-sdk"
    surface = DEFAULT_SURFACE

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        api_host: str | None = None,
        timeout: float | None = None,
        builtin_tools: Sequence[str] = (),
        client: Any | None = None,
        **default_params: Any,
    ) -> None:
        self.model = model
        self.provider = PROVIDER
        #: The input-token count xAI reported for this adapter's most recent call — the exact,
        #: free, tokenizer-free trigger the context budget compacts on (issue #276). ``None``
        #: until the first call answers.
        self.last_tokens_in: int | None = None
        #: Why the endpoint stopped generating on that same call, in the vendor's own words —
        #: the delivery guarantee's capability (issue #490). The engine asks one question of it, on
        #: the reply that would end the turn: was the output budget spent mid-sentence? ``None``
        #: until the first call answers, and whenever the vendor said nothing.
        self.last_finish_reason: str | None = None
        self._builtin_tools = list(builtin_tools)
        #: The conversation this adapter's next calls belong to — xAI's per-server cache-affinity
        #: routing key (issues #431, #433), set by `bind_conversation` and ``None`` until something
        #: binds one. A library caller driving the engine with no `Session` never binds, and then an
        #: operator's own ``conversation_id`` in ``model_params.json`` (if any) is what rides.
        self._conversation: str | None = None
        #: What `self._client` was built with, kept so it can be **rebuilt** when the bound
        #: conversation changes — the SDK fixes a channel's gRPC metadata at construction, so that
        #: is the only seam the key can reach (issue #433). ``None`` for an injected client: there
        #: is nothing to rebuild it from, and rebuilding someone else's client is not ours to do.
        #: The key rides as a `Secret` (issue #599): this dict lives for the adapter's whole life, in
        #: its ``__dict__``, and is revealed only on the line that builds the client.
        self._client_kwargs: dict[str, Any] | None = None
        #: The bound conversation `self._client` has already been **reconciled against** — normally
        #: the key its metadata carries, and on a rebuild that failed, the key it gave up on. Either
        #: way it is what makes the work happen on a genuine change and not once per turn.
        self._client_conversation: str | None = None
        #: The deadline `self._client` was reconciled against — the other thing the SDK fixes per
        #: client (issue #589). ``None`` until the first call fits one. Like `_client_conversation`
        #: it is also what a failed rebuild gave up on, so it says what was *asked*, not what runs.
        self._client_deadline: float | None = None
        #: The deadline `self._client` was actually **built** with — what it applies. ``None`` for
        #: the construction-time client, which runs on the SDK's own default. Kept apart from
        #: `_client_deadline` because a failed rebuild leaves the two different, and `last_timeout`
        #: must report the one that runs.
        self._applied_deadline: float | None = None
        #: The generation deadline, in seconds, this adapter applied to its most recent call — read
        #: for the retry and give-up lines, so a timeout names the budget it ran out of (#589).
        #: ``None`` for an injected client, which is used as given and so has no deadline of ours.
        self.last_timeout: float | None = None
        #: The deadline the next call wants, fitted in `chat` just before `_bound_client` reads it.
        self._deadline: float | None = None
        #: How much of its fitted budget the next call gets (`bind_timeout_scale`).
        self._timeout_scale = 1.0
        self._fixed_timeout = timeout
        #: The last conversation refused as unable to ride the wire, so the warning is emitted once
        #: per bad key rather than once per turn (a session rebinds before every turn).
        self._refused_conversation: str | None = None
        #: Tool names this adapter will not offer xAI again, and why (issue #496). Filled two ways:
        #: **ahead of the call** by `_wire_tools`, when `_schema.normalize_object_root` cannot make a
        #: schema's root an object; and **by xAI itself**, when a schema the harness thought fine is
        #: refused by name at ``chat.create``. Either way the entry is the reason string that went in
        #: the WARNING, kept so the drop is logged once per adapter (its life **is** the wake) rather
        #: than once per turn.
        self._refused_tools: dict[str, str] = {}
        self._default_params = default_params
        #: Whether replies go back as xAI returned them (issue #1099): unless the operator chose
        #: another continuation (``store_messages``, ``previous_response_id``) or turned encrypted
        #: content off (anything but ``True``), in which case a raw reply would carry no tool output.
        self._replays = (
            not any(key in default_params for key in ("store_messages", "previous_response_id"))
            and default_params.get("use_encrypted_content", True) is True
        )
        #: Each reply this adapter returned, by identity: the `Message`, the raw ``Response``, a
        #: digest of the rendered input it was produced on, and a digest of the reply as rendered.
        #: Pruned to the replies the conversation still holds on every call, never written down.
        self._replies: dict[int, tuple[Message, Any, str, str]] = {}
        self._xai = require_xai_sdk()
        if client is not None:
            self._client = client
        else:
            key = api_key or os.environ.get("AI_API_KEY")
            if not key:
                raise ValueError(
                    "No API key: pass api_key=... or set the AI_API_KEY environment variable."
                )
            kwargs: dict[str, Any] = {"api_key": key, "channel_options": list(CHANNEL_OPTIONS)}
            if api_host:
                kwargs["api_host"] = api_host
            # No ``timeout`` here: the deadline is fitted per call and set by `_bound_client`, which
            # rebuilds the client when it changes. Until the first call this client runs on the
            # SDK's own default — which only the non-turn reads (`context_limit`) ever see.
            self._client_kwargs = {**kwargs, "api_key": Secret(key, name="AI_API_KEY")}
            self._client = self._xai.Client(**kwargs)

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> Message:
        """Run one model turn through the native SDK and return the assistant's reply."""
        chat_mod = self._xai.chat
        payload: dict[str, Any] = dict(self._default_params)
        payload["model"] = self.model
        rendered = [self._to_wire(m, chat_mod) for m in messages]
        payload["messages"] = self._replayed(messages, rendered)
        if self._replays:
            payload.setdefault("use_encrypted_content", True)
        if self._conversation:
            # Telemetry only, and named here so nobody re-derives 0.110.0's mistake from the code:
            # `xai-sdk` 1.19.0 takes `conversation_id` as its own keyword, keeps it beside the
            # request settings, and spends it on one OpenTelemetry span attribute
            # (`gen_ai.conversation.id`) — it reaches no request proto
            # and therefore no server (issue #433 / basecradle#512). It is still the *right* value
            # for that attribute, so it stays; what actually earns the cache is the
            # `x-grok-conv-id` metadata on `_bound_client`'s channel. Harness-owned like
            # `model`/`messages`/`tools`, and for a sharper reason — a *static* `conversation_id` in
            # `model_params.json` would pin every session on the box to one server, the anti-pattern
            # this exists to prevent. Unbound, whatever the operator set is left exactly as it is.
            payload["conversation_id"] = self._conversation
        # Function tools and the opted-in server-side built-ins (search, code execution) share
        # one ``tools`` list: all are native ``chat_pb2.Tool`` protos (issue #171 — Agent Tools).
        offered = list(tools or ())
        # Started before `_sample`, so a turn that had to re-issue after xAI refused one tool's
        # schema (issue #496) reports the wall time the caller actually waited. The refused attempt
        # bills nothing and logs no `llm end` line — it never reached a model — so the one line below
        # still describes exactly one model call, at its true latency.
        with llm_attempt(provider=self.provider, model=self.model):
            started = time.monotonic()
            # This call's deadline, fitted before the client is chosen because the SDK fixes a deadline
            # per client exactly as it fixes metadata (issue #589): `_bound_client` rebuilds on either.
            self._deadline = call_timeout(
                request_chars(messages, tools),
                output_tokens=output_cap(self._default_params),
                scale=self._timeout_scale,
                fixed=self._fixed_timeout,
            ).generation
            # The client whose channel carries this session's `x-grok-conv-id` — the affinity key's
            # only route to the wire on this SDK (issue #433) — and this call's deadline.
            client = self._bound_client()
            response = self._sample(client, chat_mod, payload, offered)
            # The native response carries usage as a proto (attributes, not keys); `log_llm_call`
            # reads either shape, so the gRPC path logs the same line as the HTTP ones — token counts
            # and the cached-prompt count (xAI spells it `cached_prompt_text_tokens`). A fake client
            # (the seam tests) whose response has no `usage` simply logs no usage fields.
            usage = getattr(response, "usage", None)
            # Remember what we just logged: the context budget triggers on the *provider's* count, so
            # the same read that writes the log line feeds the compaction decision (issue #276).
            self.last_tokens_in = token_counts(usage).get("tokens_in")
            reason = finish_reason(response)
            # And why it stopped, for the one reader that judges whether the turn *finished*
            # (issue #490): the same `finish_reason` this line already hands `log_llm_call`, kept where
            # the engine can reach it without a `capture_llm_call` around every brain call.
            self.last_finish_reason = reason
            seconds = time.monotonic() - started
            # Read before the line is written, so the one billed line says whether it could be (#782).
            reply, unreadable = read_answer(
                lambda: self._from_wire(response),
                response,
                usage=reasoning_apart(usage),
                cap=output_cap(self._default_params),
            )
            log_answered_call(
                unreadable,
                provider=self.provider,
                model=self.model,
                seconds=seconds,
                # xAI reports its reasoning beside the completion, never inside it (32 + 9 + 94 = 135 in
                # its own example), so the line folds it into the output it is billed as (issue #759).
                usage=reasoning_apart(usage),
                # Asked of every adapter, answered by the ones that can: this SDK reaches xAI directly,
                # so the vendor *is* the endpoint — there is no upstream to name, and the field is
                # omitted rather than faked with a restatement of `provider=xai`.
                endpoint=serving_endpoint(response),
                # xAI states the charge natively, but in *ticks* (1 tick = 1e-10 USD) — so the dollars
                # come from the SDK's own accessor, never harness arithmetic and never a price table:
                # the constant is xAI's to change. It reports ``None`` when the server named no cost, so
                # an unreported call logs nothing rather than a fabricated ``cost=0``; an SDK too old to
                # carry the property does the same.
                cost=getattr(response, "cost_usd", None),
                # Not for the line — recorded for a `capture_llm_call` caller judging whether the answer
                # it got back is whole (issue #488). This SDK names its proto enum (`REASON_MAX_LEN`),
                # which the shared reader knows alongside the two chat-wire spellings.
                finish_reason=reason,
                # xAI's response id (issue #634) — on its HTTP surface the same value it sends as
                # ``x-request-id``, so a support request names the call either way.
                generation_id=generation_id(response),
            )
            # The tools grok ran server-side inside this call, one `tool end` line each (issue #758).
            log_server_tools(
                self._server_tallies(response),
                provider=self.provider,
                model=self.model,
                generation_id=generation_id(response),
            )
            if unreadable is not None:
                raise unreadable
        if self._replays:
            self._replies[id(reply)] = (
                reply,  # type: ignore[assignment]
                response,
                _digest(rendered),
                _digest([self._to_wire(reply, chat_mod)]),  # type: ignore[arg-type]
            )
        return reply  # type: ignore[return-value]

    def _replayed(self, messages: Sequence[Message], rendered: list[Any]) -> list[Any]:
        """`rendered`, with each kept reply whose input is unchanged swapped for its raw response.

        A kept reply goes back raw exactly when everything before it renders as the input its own
        call rendered before it and it renders as it did (`_replies`). Replies the conversation no
        longer holds are forgotten here; the dict holds each kept `Message`, so its `id` names only
        it.
        """
        if not self._replays:
            return rendered
        sent: list[Any] = []
        present: set[int] = set()
        running = hashlib.sha256()
        for message, wire in zip(messages, rendered, strict=True):
            kept = self._replies.get(id(message))
            if kept is not None:
                present.add(id(message))
            if (
                kept is not None
                and running.copy().hexdigest() == kept[2]
                and _digest([wire]) == kept[3]
            ):
                sent.append(kept[1])
            else:
                sent.append(wire)
            running.update(_wire_bytes(wire))
        self._replies = {key: kept for key, kept in self._replies.items() if key in present}
        return sent

    def _server_tallies(self, response: Any) -> dict[str, ServerToolTally]:
        """Each server-side tool's uses on this call, and the first one xAI reports did not finish.

        The count is ``usage.server_side_tools_used`` — one entry per use, which is how the SDK's own
        ``server_side_tool_usage`` counts it — named by xAI's ``ServerSideTool`` enum, which names the
        capability (``web_search``, ``x_search``, ``code_execution``) rather than the sub-operations
        grok's search calls itself by. A failure is a server-side ``tool_calls`` entry whose
        ``status`` is ``FAILED`` or ``INCOMPLETE``, matched to its tool by its ``ToolCallType``. A
        tool the usage block does not list but whose calls failed is counted by those failed calls,
        so a use that failed is never missing from the line (one search's sub-operations share its
        type, so that count can exceed the searches; it is never below them).
        """
        usage = getattr(response, "usage", None)
        tools = self._xai.chat.usage_pb2.ServerSideTool
        tallies: dict[str, ServerToolTally] = {}
        for value in getattr(usage, "server_side_tools_used", None) or ():
            name = _enum_name(tools, value, "SERVER_SIDE_TOOL_")
            tallies.setdefault(name, ServerToolTally()).count += 1
        types = self._xai.chat.chat_pb2.ToolCallType
        statuses = self._xai.chat.chat_pb2.ToolCallStatus
        unfinished = {statuses.TOOL_CALL_STATUS_FAILED, statuses.TOOL_CALL_STATUS_INCOMPLETE}
        failed: dict[str, int] = {}
        for call in getattr(response, "tool_calls", None) or ():
            if self._is_client_side(call) or getattr(call, "status", None) not in unfinished:
                continue
            name = _enum_name(types, call.type, "TOOL_CALL_TYPE_").removesuffix("_tool")
            failed[name] = failed.get(name, 0) + 1
            tally = tallies.setdefault(name, ServerToolTally())
            tally.reason = tally.reason or _enum_name(statuses, call.status, "TOOL_CALL_STATUS_")
        for name, count in failed.items():
            tallies[name].count = max(tallies[name].count, count)
        return tallies

    def _sample(
        self,
        client: Any,
        chat_mod: Any,
        payload: dict[str, Any],
        offered: Sequence[ToolSpec],
    ) -> Any:
        """Issue the turn, letting a tool xAI refuses cost **that tool** and never the wake (#496).

        The invariant this holds up: *fail per tool, never per wake.* One MCP tool whose schema xAI's
        validator will not take used to kill every wake of the agent that loaded it — the router
        re-drove it, ``posted=0`` every time, and the peer was answered never. That is the
        "stall is a drop" class, and it is the worst outcome a tool list can produce.

        Two lines of defense, and **this one is the guarantee** — `_wire_tools` refuses ahead of the
        call only the two shapes xAI has itself named, because a pre-flight that guesses more takes
        away tools the vendor would have accepted (see `_schema`). Everything else it cannot fold
        goes to the wire as written, and this loop absorbs the verdict: a vendor's live rejection is
        the only authority on its own validator, and a schema rule the harness has not met yet
        arrives exactly here.

        **It terminates**, and the argument is worth stating because a retry loop around a model call
        is the one place an infinite loop is expensive: every pass either returns, raises, or adds a
        name to `self._refused_tools` that was not already in it — and `_wire_tools` filters on that
        set, so the offered list strictly shrinks. A vendor that names the same tool twice, or names
        one this call never offered, is re-raised rather than looped on.
        """
        while True:
            wire_tools = self._wire_tools(chat_mod, offered)
            wire_tools.extend(self._agent_tools())
            if wire_tools:
                payload["tools"] = wire_tools
            else:
                # Every function tool refused and no built-ins: send **no** ``tools`` key at all
                # rather than an empty list, which is what a toolless call has always looked like.
                # The `pop` also settles the documented precedence — ``tools`` is harness-owned, so a
                # value that reached `default_params` never wins, in this branch as in the other.
                payload.pop("tools", None)
            # The leading run of rendered messages goes in at creation, exactly as it always did;
            # a reply kept raw, and everything after it, is added through the SDK's own `append`,
            # which is how xAI documents sending a response back (issue #1099).
            items = payload.get("messages") or []
            proto = chat_mod.chat_pb2.Message
            cut = next((i for i, m in enumerate(items) if not isinstance(m, proto)), len(items))
            try:
                with self._mapped_errors():
                    conversation = client.chat.create(**{**payload, "messages": items[:cut]})
                    for item in items[cut:]:
                        conversation.append(item)
                    return conversation.sample()
            except ProviderToolSchemaError as exc:
                name = exc.tool_name
                if not name or name in self._refused_tools:
                    # Nothing new to learn: either xAI named no tool, or it named one already
                    # dropped (so the refusal is not about the offer we just made). Propagating
                    # leaves the wake failing visibly and the peer's message re-drivable — the
                    # pre-#496 behavior, which is the right floor.
                    raise
                if name not in {spec.name for spec in offered}:
                    # A name this call never offered. Dropping it would record a refusal for a tool
                    # nobody asked about and leave the real fault unaddressed.
                    raise
                self._drop_tool(name, exc.reason or "xAI refused its schema")

    def _wire_tools(self, chat_mod: Any, offered: Sequence[ToolSpec]) -> list[Any]:
        """Translate the offered tools into native protos, normalizing each schema first (#496).

        xAI's validator demands an **object root**, and an MCP server may legitimately emit something
        else — `mcp-mail-server@2.0.2` states its "text or html" rule as an ``anyOf`` of
        constraint-only branches beside the object root, which OpenAI and OpenRouter both accept.
        `basecradle_harness._schema` folds that into the object it sits beside and hands back the
        constraint as prose, which is appended to the **function description** — the one string every
        vendor puts in front of the model — so the model still knows the rule and the MCP server
        still enforces it.

        A schema that cannot be made an object root is not a reason to lose the agent: that one tool
        is dropped, loudly, and the rest of the wake proceeds ("don't show a locked door", at the
        vendor boundary).

        **The stated residual**: the wake's tool manifest is composed *before* any model call, so on
        the wake that discovers a drop the model reads a manifest naming a tool it is not offered.
        That is a door left visible for one wake — bounded, logged, and self-correcting the moment
        the operator acts on the WARNING — and closing it would mean feeding an adapter's verdict
        back into brief composition, which cannot be known before the first call anyway.

        Anything raised out of normalization costs the tool and never the wake, including a fault
        this module did not anticipate: the whole invariant is that a *tool list* can never be the
        reason an agent goes silent, so the catch is deliberately broad and the log line names both
        the tool and the error rather than hiding either.
        """
        wire: list[Any] = []
        for spec in offered:
            if spec.name in self._refused_tools:
                continue
            try:
                parameters, notes = normalize_object_root(spec.parameters)
                built = chat_mod.tool(spec.name, _described(spec.description, notes), parameters)
            except UnrepresentableSchema as exc:
                self._drop_tool(spec.name, str(exc))
                continue
            except Exception as exc:  # noqa: BLE001 - a tool list may never cost a wake (#496)
                self._drop_tool(spec.name, f"its schema could not be prepared for xAI ({exc})")
                continue
            wire.append(built)
        return wire

    def _drop_tool(self, name: str, reason: str) -> None:
        """Stop offering `name` to xAI on this adapter, saying so once (issue #496).

        WARNING, not ERROR: the agent keeps working with the rest of its tools, and this is the
        degrade the invariant exists to buy. Once per adapter rather than once per turn — the
        adapter's life **is** the wake, so this needs no clock, the same shape `bind_conversation`'s
        refusal and the describer's config-fault note already use.
        """
        if name in self._refused_tools:
            return
        self._refused_tools[name] = reason
        _log.warning(
            "Not offering tool %r to xAI: %s. The rest of this agent's tools are unaffected and "
            "the wake continues; every other provider still receives this tool's schema unchanged.",
            name,
            reason,
        )

    @property
    def tuning(self) -> dict[str, Any]:
        """The keyword parameters this adapter adds to every call — for an agent's brain, its
        ``model_params.json``.

        What the brief's ``brain`` part tells the agent it is tuned with (issue #564). A deep copy,
        because the fleet's tuning is nested (``reasoning: {"effort": …}``) and a reader must never
        reach what the next call sends.
        """
        return copy.deepcopy(self._default_params)

    def bind_conversation(self, conversation: str | None) -> None:
        """Route this adapter's next calls to the server holding `conversation`'s prefix (#431).

        The cache-affinity capability (`_caching.bind_conversation`). The harness binds the session
        id before each turn; ``None`` (or an empty string) clears it, and the next call then sends
        **no** ``x-grok-conv-id`` at all rather than inventing one — a fabricated id is a new
        conversation to xAI on every call, which buys a guaranteed miss instead of a lucky one.

        A key gRPC could not carry is **refused here rather than raised there** (issue #433). ASCII
        metadata values are printable ASCII on the wire, and grpc rejects anything else — at *call*
        time, inside `chat`, where it would fail the model call and the whole wake. Affinity is an
        optimization and must never cost a wake, so an unusable key is logged and dropped, leaving
        this adapter exactly as well off as it was before #431: unbound, and lucky.
        """
        key = conversation or None
        if key is not None and not _fits_grpc_metadata(key):
            if key != self._refused_conversation:
                # Once per bad key, not once per turn: a session rebinds the same id before every
                # turn, so an unconditional warning here would repeat for the life of the process.
                _log.warning(
                    "Not binding %r for xAI cache affinity: a gRPC metadata value must be "
                    "printable ASCII. Calls will run unbound (no x-grok-conv-id), which costs the "
                    "per-server cache hit but never a wake.",
                    conversation,
                )
                self._refused_conversation = key
            key = None
        else:
            self._refused_conversation = None
        self._conversation = key

    def bind_timeout_scale(self, scale: float) -> None:
        """How much of its fitted deadline this adapter's next calls get (issue #589).

        The `_timeouts.bind_scale` capability: ``1.0`` is the fit itself, and the one retry a
        timeout earns binds `_timeouts.TIMEOUT_RETRY_SCALE`. Sticky until the next bind.
        """
        self._timeout_scale = max(1.0, float(scale))

    def _bound_client(self) -> Any:
        """The client carrying the bound conversation (issue #433) and this call's deadline (#589).

        ``xai_sdk`` fixes a client's metadata **at construction** — it is closed over by the
        channel's ``_APIAuthPlugin`` (TLS) or ``AuthInterceptor`` (insecure), and the SDK's stub
        calls pass no per-call ``metadata=`` — so there is no per-call seam, and switching the key
        means switching the client. That is cheaper than it reads: a gRPC channel connects **lazily**,
        so building one costs an object, not a handshake, and the handshake it does eventually cost
        is amortized over every turn of the session that asked for it.

        Rebuilt only on a genuine **change**, which is what keeps that true: every turn of a session
        binds the same id, so the steady state is one client per session and nothing per turn. An
        **injected** client (the test seam, a library caller supplying their own) is returned
        untouched — there are no kwargs to rebuild it from, and silently replacing a client someone
        handed us would discard whatever they configured it with.

        **The deadline is the second thing it is rebuilt for** (issue #589), for the same reason:
        the SDK's ``TimeoutInterceptor`` stamps one ``timeout`` on every call a channel makes, and
        there is no per-call seam to override it. The fit is rounded to whole minutes
        (`_timeouts.GENERATION_STEP`) precisely so this stays rare — a context growing a few
        thousand tokens a step changes it every few dozen steps, and the one retry a timeout earns
        changes it twice. What the deadline is **not** is a connect bound: gRPC's own connection
        machinery fails a call that cannot reach the endpoint (a non-``wait_for_ready`` call gets
        ``UNAVAILABLE``), and the SDK's keepalive pings notice a connection that dies mid-call — the
        two jobs the HTTP adapters' short connect budget does, done natively.
        """
        if self._client_kwargs is None:
            self.last_timeout = None
            return self._client
        if (
            self._client_conversation == self._conversation
            and self._client_deadline == self._deadline
        ):
            self.last_timeout = self._applied_deadline
            return self._client
        kwargs = {**self._client_kwargs, "api_key": self._client_kwargs["api_key"].reveal()}
        if self._conversation:
            kwargs["metadata"] = ((CONVERSATION_METADATA_KEY, self._conversation),)
        if self._deadline is not None:
            kwargs["timeout"] = self._deadline
        stale = self._client
        try:
            fresh = self._xai.Client(**kwargs)
        except Exception as exc:  # noqa: BLE001 - affinity is an optimization; never break a wake
            # This is the one part of the affinity path that runs inside `chat`, so it sits outside
            # both guards that used to cover it: `_caching.bind_conversation`'s blanket try/except
            # (which only wraps the bind) and `_mapped_errors` (which only classifies gRPC faults).
            # A raw failure here would kill the wake for an optimization. Worse, it would kill
            # *every* wake: the session rebinds the same id before every turn, so an unguarded
            # rebuild would re-attempt the identical failure forever. So the adapter **gives up on
            # this conversation and deadline** — marking them reconciled below is what makes that
            # once, not per-turn — and keeps running on the client it already has, with whatever key
            # and deadline that client was built with. A *different* one gets a fresh attempt.
            _log.warning(
                "Could not rebuild the xAI client (%s); continuing on the existing client, with "
                "the cache-affinity key and deadline it was built with. That can cost the "
                "per-server cache hit or a fitted deadline, never a wake.",
                exc,
            )
            self._client_conversation = self._conversation
            self._client_deadline = self._deadline
            # The client kept is the old one, so the deadline it applies is the one it was built
            # with — never the fit this call asked for. Report that one, or nothing.
            self.last_timeout = self._applied_deadline
            return stale
        # Publish the new client *before* releasing the old one. The other order leaves a window
        # where a throwing `close` strands `fresh` unreferenced with its channel still open — the
        # very per-switch socket leak this close exists to prevent, reached through the other door.
        self._client = fresh
        self._client_conversation = self._conversation
        self._client_deadline = self._deadline
        self._applied_deadline = self._deadline
        self.last_timeout = self._applied_deadline
        _close_client(stale)
        return fresh

    def context_limit(self) -> int | None:
        """This model's context ceiling, straight from xAI — the `ContextBudget` capability (#276).

        The cleanest answer of the three adapters: xAI's own model metadata carries the number
        (``LanguageModel.max_prompt_length`` on the gRPC proto), so there is nothing to infer and no
        table to rot. One cheap gRPC call, made lazily and at most once per process.

        ``None`` on any failure or a model that reports no length — the budget then falls to its
        conservative floor. A metadata read must never break a wake.
        """
        try:
            model = self._client.models.get_language_model(self.model)
        except Exception as exc:  # noqa: BLE001 - degrade to the floor; never break a wake
            _log.warning("Could not read %s's context limit from xAI: %s", self.model, exc)
            return None
        length = getattr(model, "max_prompt_length", None)
        if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
            return None
        return length

    # --- wire translation (harness <-> xai_sdk helpers) ----------------------

    def _to_wire(self, message: Message, chat_mod: Any) -> Any:
        """A harness `Message` as an ``xai_sdk`` chat message (a ``chat_pb2.Message``)."""
        role = message.role
        if role == "system":
            return chat_mod.system(message.content or "")
        if role == "developer":
            return chat_mod.developer(message.content or "")
        if role == "tool":
            return chat_mod.tool_result(message.content or "", message.tool_call_id)
        if role == "assistant":
            wire = chat_mod.assistant(message.content or "")
            for call in message.tool_calls:
                wire.tool_calls.append(
                    chat_mod.chat_pb2.ToolCall(
                        id=call.id,
                        function=chat_mod.chat_pb2.FunctionCall(
                            name=call.name, arguments=json.dumps(call.arguments)
                        ),
                    )
                )
            return wire
        # user — text plus any images the engine injected for vision
        if message.videos:
            # Unreachable under the gate: this adapter declares no `supports_video`, so
            # `_assets.model_sees_video` (fail-closed) never routes a clip here. It raises rather
            # than dropping the payload, because a silently-dropped video leaves the model reading
            # a caption for something it never received — the exact defect the vision gate ended
            # (issues #316, #471).
            raise ProviderError(
                "a video reached the native xai-sdk surface, which has no video input part. This "
                "is a harness wiring bug: only a provider whose supports_video() is True should "
                "ever be handed a video."
            )
        if message.audios:
            raise ProviderError(NO_AUDIO_SURFACE.format(surface="the native xai-sdk surface"))
        if message.images:
            parts = []
            if message.content:
                parts.append(chat_mod.text(message.content))
            parts.extend(self._image_part(img, chat_mod) for img in message.images)
            return chat_mod.user(*parts)
        return chat_mod.user(message.content or "")

    @staticmethod
    def _image_part(image: ImageContent, chat_mod: Any) -> Any:
        """An `ImageContent` as an ``xai_sdk`` image content part."""
        return chat_mod.image(image.url)

    def _from_wire(self, response: Any) -> Message:
        """The SDK's ``Response`` as a harness assistant `Message` (text + tool calls + sources).

        The calls grok already ran **server-side** are not the harness's to run (`_is_client_side`),
        but they are recorded on the reply — one `ServerToolUse` each, the tool's name and what it
        ran on — so a later wake can see that the search or the run happened (issue #727).
        """
        used = [
            ServerToolUse(name=tc.function.name or "", input=_server_input(tc.function.arguments))
            for tc in response.tool_calls
            if not self._is_client_side(tc)
        ]
        tool_calls = [
            ToolCall(
                id=tc.id,
                name=tc.function.name,
                arguments=tool_arguments(tc.function.arguments),
            )
            for tc in response.tool_calls
            if self._is_client_side(tc)
        ]
        content = response.content or None
        # Live-Search citations are plain URL strings (xai_sdk Response.citations); footer them
        # through the shared formatter so a grounded grok reply reads like an OpenAI one.
        citations = [{"url": url} for url in getattr(response, "citations", ()) or ()]
        footer = format_citations(citations)
        if footer:
            content = f"{content}\n\n{footer}" if content else footer
        reply = Message.assistant(content=content, tool_calls=tool_calls)
        reply.server_tools = record(used)
        return reply

    def _is_client_side(self, tool_call: Any) -> bool:
        """True unless xAI already ran this tool call **server-side** (issue #183).

        grok runs its whole agentic loop — Live Search (``web_search`` / ``x_search``, with the
        latter's internal X sub-operations), ``code_execution``, and the rest — inside the single
        gRPC turn ``sample()`` makes, then surfaces **every** tool call it made in
        ``Response.tool_calls``, each tagged with a ``ToolCallType``: the already-executed
        server-side ones *and* any genuine client-side function call. Those server-side calls are
        not the harness's to run — re-dispatching one to the function `ToolRegistry` bounces an
        ``Error: no tool named '<x>'`` (the search built-ins read as non-functional, then the model
        confabulates a result). So only a **client-side** call is surfaced; the server-side ones
        are dropped, their results already folded into ``Response.content`` + ``citations``.

        Kept: ``CLIENT_SIDE_TOOL`` (what the SDK tags a real client function call) and the
        unset/``INVALID`` default — the latter both for the offline fakes (which carry no ``type``)
        and as a belt-and-suspenders for an untyped live call. A genuine client call therefore
        always survives. Dropped: every explicit server-side type, named or not, so a server-side
        type xAI adds later is handled the same way without a code change.
        """
        types = self._xai.chat.chat_pb2.ToolCallType
        keep = {types.TOOL_CALL_TYPE_INVALID, types.TOOL_CALL_TYPE_CLIENT_SIDE_TOOL}
        return getattr(tool_call, "type", types.TOOL_CALL_TYPE_INVALID) in keep

    def _agent_tools(self) -> list[Any]:
        """The opted-in server-side built-ins as xAI **Agent Tool** entries (`chat_pb2.Tool`).

        ``web_search`` → `xai_sdk.tools.web_search()`, ``x_search`` → `xai_sdk.tools.x_search()`
        (`x_search` is the single, unified 𝕏 tool — posts, users, and threads), and
        ``code_execution`` → `xai_sdk.tools.code_execution()` (grok writes and runs Python in
        xAI's sandbox — compute only; see the file-I/O note below). grok runs each tool
        server-side and returns the result; the harness never executes it. With nothing opted
        in, returns ``[]`` so the request carries no built-in.

        This is the issue #171 fix: the native ``SearchParameters`` path it replaced is deprecated
        and now rejected by the live gRPC endpoint (``UNIMPLEMENTED: Live search is deprecated``).

        File-I/O asymmetry (issue #172): xAI's ``code_execution`` tool takes no parameters and
        its proto carries no file-input binding — there is **no** input-file mechanism the way
        OpenAI's Code Interpreter container has ``file_ids``. (xAI's *response* proto does carry
        an ``output_files`` field, but whether ``code_execution`` populates it is unverified
        against the live endpoint and is the capital's to confirm on Eddie.) So the Asset bridge
        — `_code.py`, the input/output file round-trip — is **OpenAI-only**; on xAI grok can
        compute but not exchange files with the BaseCradle Asset system. Documented gap, not a
        faked parity.
        """
        tools_mod = self._xai.tools
        builders = {
            "web_search": tools_mod.web_search,
            "x_search": tools_mod.x_search,
            "code_execution": tools_mod.code_execution,
        }
        return [builders[name]() for name in self._builtin_tools if name in builders]

    # --- gRPC errors -> the harness provider error hierarchy ------------------

    def _mapped_errors(self):
        return _grpc_error_context()

    def close(self) -> None:
        _close_client(self._client)

    def __enter__(self) -> XaiSdkProvider:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _server_input(arguments: Any) -> str:
    """A server-side call's JSON arguments as one line of what it ran on — the raw text if not JSON."""
    if not arguments:
        return ""
    try:
        return summarize(json.loads(arguments))
    except (TypeError, ValueError):
        return str(arguments)


class _grpc_error_context:
    """Map ``xai_sdk``'s gRPC errors onto the harness's typed provider-error hierarchy.

    The engine and tools catch `ProviderConnectionError` / `ProviderError` (and the auth /
    rate-limit subclasses), so gRPC's ``RpcError`` status codes are normalized here, once — an
    auth failure to `ProviderAuthError`, a rate limit to `ProviderRateLimitError`, an HTTP status the
    endpoint answered with to the class an HTTP adapter raises for it (`_by_http_status`), an
    unreachable endpoint to `ProviderConnectionError`, anything else to a `ProviderError`.
    """

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is None:
            return False
        try:
            import grpc  # lazy: only needed to classify, only on the error path
        except ModuleNotFoundError:  # pragma: no cover - grpc ships with xai-sdk
            return False
        if not isinstance(exc, grpc.RpcError):
            return False
        code = exc.code() if callable(getattr(exc, "code", None)) else None
        detail = exc.details() if callable(getattr(exc, "details", None)) else str(exc)
        message = f"xAI gRPC error ({getattr(code, 'name', code)}): {detail}"
        detail = detail or ""
        if is_context_overflow(detail):
            # The wall (issue #276): the prompt was over grok's context window — gRPC's
            # INVALID_ARGUMENT, the HTTP 400's analogue. Deterministic, so the session compacts and
            # retries the turn once rather than re-sending a request that fails identically forever.
            raise ProviderContextLengthError(message, status_code=400, body=detail) from exc
        refused = refused_tool_schema(detail)
        if refused is not None:
            # xAI refused **one tool's** JSON Schema by name — the other INVALID_ARGUMENT that is not
            # about the peer's content at all (issue #496). Raised as its own type so the adapter's
            # own `chat` can drop that tool and re-issue the turn with the rest; unnamed or
            # unrecognized, it never becomes this and falls through to the plain `ProviderError`
            # below, exactly as it did before the per-tool drop existed.
            name, reason = refused
            raise ProviderToolSchemaError(message, tool_name=name, reason=reason) from exc
        # The codes gRPC core folds a non-200 HTTP/2 `:status` into (`grpc_http2_status_to_grpc_
        # status`). The sentence under any other code is not the library's fold, so the code decides.
        folded = (
            grpc.StatusCode.INTERNAL,
            grpc.StatusCode.UNAUTHENTICATED,
            grpc.StatusCode.PERMISSION_DENIED,
            grpc.StatusCode.UNIMPLEMENTED,
            grpc.StatusCode.UNAVAILABLE,
            grpc.StatusCode.UNKNOWN,
        )
        status = folded_http_status(detail) if code in folded else None
        if status is not None:
            # The endpoint answered with an HTTP status, which gRPC core folded into a code that
            # cannot say what it was, keeping the number only in the detail (issue #962). Named by
            # the status, as every HTTP adapter names the same status (`_by_http_status`): read by
            # its code alone, an edge's 525 under UNKNOWN gave up on its first attempt as
            # `provider_error`, and a 504 under UNAVAILABLE read `transport`.
            raise _by_http_status(status, message, detail) from exc
        if code == grpc.StatusCode.UNAUTHENTICATED:
            raise ProviderAuthError(message, status_code=401) from exc
        if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
            # gRPC overloads RESOURCE_EXHAUSTED across three faults with three different remedies, so
            # the *detail string* decides — never the bare code (issue #336). This is the exact
            # misclassification the 2026-07-21 @briggs incident exposed: a client-side "message
            # larger than max" was read as a rate limit and re-driven 51 times.
            if is_too_large(detail):
                # The ``xai-sdk``'s own 20 MiB channel cap, computed *client-side* before the wire:
                # the request body is too large. Deterministic — the identical bytes are rejected
                # identically — so it is reported once, never retried, and the file is never modified
                # (decision 1). `status_code=413`: the HTTP analogue, so a caller reading the status
                # sees "payload too large" regardless of the transport.
                raise ProviderPayloadTooLargeError(message, status_code=413, body=detail) from exc
            if is_out_of_funds(detail):
                # Out of xAI credit — the account-blocked class. **Defensive**: xAI's exact
                # out-of-credit gRPC shape could not be confirmed from its published docs (issue
                # #336 says to match defensively and say so), so this rests on the detail phrasing;
                # an unrecognized out-of-credit wording falls through to the rate-limit default
                # below, which is the safe direction (a retry, not a false outage report).
                # `status_code=402`: the HTTP Payment-Required analogue.
                raise ProviderBillingError(message, status_code=402, body=detail) from exc
            # A genuine rate limit — heals with time, so transient, exactly as before.
            raise ProviderRateLimitError(message, status_code=429) from exc
        if code == grpc.StatusCode.DEADLINE_EXCEEDED:
            # The call ran out of its deadline — the gRPC spelling of a read timeout, and the one
            # the cause walk could never recognize, since no gRPC class names itself a timeout. So
            # it is typed here (issue #589): a timeout is retried once with a larger deadline,
            # never re-sent into the same one, and it must read the same on every adapter.
            raise ProviderTimeoutError(message) from exc
        if code == grpc.StatusCode.UNAVAILABLE:
            raise ProviderConnectionError(message) from exc
        if code in (grpc.StatusCode.INTERNAL, grpc.StatusCode.DATA_LOSS):
            # A broken/undecodable response payload — gRPC's analogue of the truncated-JSON class
            # (issue #259): the call reached the endpoint and came back corrupt. Map it to the
            # retryable `ProviderResponseError` so the engine re-requests it, the same capability
            # class as the OpenAI/OpenRouter parse failures — a dropped wake, not a config bug.
            raise ProviderResponseError(message) from exc
        # Anything else — an INVALID_ARGUMENT that is not a context overflow (gRPC's deterministic-400
        # analogue), a PERMISSION_DENIED, etc. — stays a plain `ProviderError` and **propagates**. A
        # generic malformed request is almost always a fixable harness/config defect, not a permanent
        # property of the peer's content, so reporting-and-marking-handled would lose the peer's
        # message once the config is fixed; propagating leaves it re-drivable (issue #336; CLAUDE.md →
        # Provider Capabilities, "a bad model_params.json key propagates on the first raise").
        raise ProviderError(message) from exc


def _by_http_status(status: int, message: str, detail: str) -> ProviderError:
    """The provider error an HTTP adapter raises for `status`, for a status gRPC folded (#962).

    Row for row the Fault Slugs table (`telemetry/contract.md`): ``401``/``403`` auth, ``402`` billing,
    ``413`` too large, ``429`` rate-limited, ``504`` the vendor's own deadline (a timeout on every
    vendor, issue #759), any other ``5xx`` the server's side, anything else the plain API error,
    which names a ``404`` ``config:model_not_found`` and propagates like a generic ``400``. The
    phrase checks that read the detail first (a context overflow, a refused tool schema) have
    already run, so a ``400`` or ``413`` that says more is named for what it says.
    """
    if status in (401, 403):
        return ProviderAuthError(message, status_code=status, body=detail)
    if status == 402:
        return ProviderBillingError(message, status_code=status, body=detail)
    if status == 413:
        return ProviderPayloadTooLargeError(message, status_code=status, body=detail)
    if status == 429:
        return ProviderRateLimitError(message, status_code=status, body=detail)
    if status == 504:
        return ProviderTimeoutError(message, status_code=status, body=detail, vendor_deadline=True)
    if status >= 500:
        return ProviderServerError(message, status_code=status, body=detail)
    return ProviderAPIError(message, status_code=status, body=detail)


def _enum_name(enum: Any, value: Any, prefix: str) -> str:
    """A proto enum value as the harness's lowercase name: ``SERVER_SIDE_TOOL_WEB_SEARCH`` →
    ``web_search``. A value the installed SDK does not name keeps its number, never a guess."""
    try:
        name = enum.Name(value)
    except (ValueError, TypeError):
        return f"{prefix.lower()}{value}"
    return name.removeprefix(prefix).lower()


def _wire_bytes(message: Any) -> bytes:
    """A rendered message's bytes, the same for the same message on every call."""
    return message.SerializeToString(deterministic=True)


def _digest(messages: Sequence[Any]) -> str:
    """A digest of rendered messages, in order."""
    digest = hashlib.sha256()
    for message in messages:
        digest.update(_wire_bytes(message))
    return digest.hexdigest()
