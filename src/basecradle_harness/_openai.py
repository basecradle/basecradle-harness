"""The ``openai`` vendor-SDK adapter — the default ``AI_SDK``, and the generic profile's.

The harness reaches an LLM **only through a vendor's official SDK**, never hand-rolled HTTP.
This is that adapter for ``AI_SDK=openai``: a thin wrapper over the real ``openai`` package
that satisfies the `Provider` seam. It drives @jt's whole model stack — the conversation loop,
the server-side ``web_search`` built-in, function/tool calling, and vision (image input) —
through ``client.responses`` / ``client.chat.completions``, so the harness ships zero of its
own code to hit a model endpoint.

Two surfaces, one adapter
-------------------------
``surface`` is an **internal option** of this adapter, not a top-level config axis:

- ``"responses"`` (the default, @jt's surface) → ``client.responses.create``. The only path
  that runs server-side built-ins (``web_search``) and the path that sees images.
- ``"chat"`` → ``client.chat.completions.create``. The portable Chat Completions surface, for
  an OpenAI-compatible endpoint (a generic vendor) that lacks Responses.

The wire translation for both is the shared, transport-free `basecradle_harness._openai_wire`
— so this class is just *SDK plumbing*: build the request dict, call the SDK, parse
``response.model_dump()`` back. This one adapter also serves the **xAI profile**, by pointing
the same ``openai`` client at ``api.x.ai`` (issue #163) — see `basecradle_harness._basecradle`. The
``openai`` package is an **optional extra** (``pip install basecradle-harness[openai]``); with
it absent, constructing this adapter raises a clear "no LLM, by design" error rather than a
bare ``ModuleNotFoundError`` deep in a wake.

The harness owns history, and inside one turn OpenAI itself continues its own stored response
--------------------------------------------------------------------------------------------
The transcript, the server-tool record and everything persisted are the harness's, and every
endpoint but one is sent the whole conversation on every call. The one is **OpenAI itself** (the
``openai`` vendor, on the Responses surface, at OpenAI's own host), and only between the steps of
one turn's tool loop (issue #1099). A Responses call that ran a web search or code keeps what it
found (the page text the model read, the code's output) and the model's reasoning only in OpenAI's
**stored response**: the items in a reply name a search's query and sources and never its text.
Sent back rendered as text and calls, as every later step used to be, the next step could not see
what the last one found and searched again (measured: 12 of 12 steps, and 10 of 12 with every
output item replayed); it also called the agent's own tool again in some runs, a duplicate action
for a tool that posts.

So the adapter remembers its last reply (`_Chain`: the `Message`, its response id, a digest of the
rendered input it answered, and the reply as rendered), and a call whose input opens with exactly
that input followed by that same reply sends ``previous_response_id`` and only the items after it.
Anything else (compaction, an elision, an edited turn, another session on this adapter, a
summarizer's call, a new turn, whose brief is spliced in afresh) is sent whole, as before, and
starts a new chain from its answer. The id is never written down, so a later wake, or one resumed
after a crash, starts with a full send. A chained step OpenAI refuses for its
``previous_response_id`` (a response not found, not stored, or not continuable) or for its length
(the stored chain carries what the transcript does not, so it can outgrow the window first) is sent
once in full, says so on one line, and ends chaining for the rest of this adapter's life.
``store: false`` in the operator's tuning means no chain. Timeouts are fitted on the whole
conversation, chained or not. ``tokens_in`` is OpenAI's count of what the call read, and on a
chained step that includes what it stored (the search text, earlier reasoning), so it reads higher
than a whole send of the same transcript would (measured: about 8,700 against 4,700 after one
search), almost all of it cached; the compaction trigger reads that count, as it reads every
call's. Nothing new is stored at OpenAI: the adapter sends no ``store``, so OpenAI keeps each
response for its default 30 days, as it did before.

Cost — stated where the endpoint states it, computed where OpenAI states none
-----------------------------------------------------------------------------
Pointed at OpenRouter, the response carries its own dollar figure and the line reports it. Pointed
at **OpenAI**, which returns tokens and no price, the line's ``cost=`` is computed from OpenAI's
published Standard rates (`basecradle_harness._openai_rates`, issue #657) and tagged
``cost_basis=computed``; a web search's per-call fee rides that call's ``web_search`` ``tool end`` line
(``kind=search.web``) — on another host, its ``cost_gap=unpriced_host`` and one ``cost unpriced
charge=search`` line per wake (issue #880) — and a code-interpreter container — whose charge no response describes — is a
stated gap, one ``cost unpriced charge=container_time`` WARNING per wake. A call the table cannot
price is one ``cost unpriced charge=tokens`` WARNING per wake per gap, and says why on its own line,
``cost_gap=<reason>`` (issue #878). Every server-side tool a
Responses call ran, on any endpoint, is a ``tool end`` line beside the call's ``llm end`` line
(``executor=server``; issue #758). Pointed at xAI, nothing is computed: the xAI surfaces state their
own prices where they state any, and a table of OpenAI's rates says nothing about xAI's.

Pointed at **refuseless**, which returns tokens and no price but publishes a live ``pricing`` object
on every row of its models list, the cost is computed from that list, read from the same host
with the same key and held while it prices (`_catalog`), and tagged ``cost_basis=computed``
(`basecradle_harness._refuseless_pricing`, issue #844). There is no table for it, by decision: a
figure the list cannot state is a ``cost unpriced charge=tokens`` gap, never an estimate. A list
that could not be read, or that answered and could not price a call, is read again after a
backoff, never held for the wake (#874, #876), and every call the list could not price says why on
its own line, ``cost_gap=<reason>``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from basecradle_harness._caching import AUTOMATIC
from basecradle_harness._context import is_context_overflow, request_chars
from basecradle_harness._deadline import bound_attempts
from basecradle_harness._exceptions import (
    ProviderAPIError,
    ProviderAudioRefusedError,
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
from basecradle_harness._faults import is_out_of_funds
from basecradle_harness._hearing import AudioInput
from basecradle_harness._messages import Message, ToolSpec
from basecradle_harness._observability import (
    CONTAINER_TIME,
    NOT_REPORTED,
    RATES_UNAVAILABLE,
    SEARCH_CHARGE,
    TOKENS_CHARGE,
    UNKNOWN_MODEL,
    UNPRICED_HOST,
    UNPRICED_TIER,
    ServerToolTally,
    finish_reason,
    generation_id,
    generation_id_header,
    llm_attempt,
    log_answered_call,
    log_cost_unpriced,
    log_server_tools,
    read_answer,
    reasoning_apart,
    reported_cost,
    routed_web_searches,
    serving_endpoint,
    stamp_generation_id,
    tally_server_tools,
    token_counts,
    usage_reported,
)
from basecradle_harness._openai_rates import (
    call_cost,
    known,
    priced_host,
    ran_container,
    search_calls,
    usage_of,
    web_search_cost,
)
from basecradle_harness._openai_wire import (
    builtin_to_responses,
    chat_message_to_wire,
    chat_response_message,
    chat_tool_to_wire,
    function_tool_to_responses,
    message_from_chat,
    message_from_responses,
    message_to_input,
    reasoning_to_send_back,
    server_tool_uses,
)
from basecradle_harness._refuseless_pricing import beyond_any_row, pricing_of
from basecradle_harness._refuseless_pricing import call_cost as listed_call_cost
from basecradle_harness._refuseless_pricing import usage_of as listed_usage
from basecradle_harness._system_turns import ANYWHERE, BEFORE_USER, PLACEMENTS, before_user
from basecradle_harness._timeouts import METADATA_TIMEOUT, call_timeout, output_cap

_log = logging.getLogger("basecradle_harness")

#: OpenAI's default API root — what the SDK targets when no ``base_url`` is given.
DEFAULT_BASE_URL = "https://api.openai.com/v1"
#: This adapter's surfaces (see the module docstring), as an **SDK-scoped** declaration: the
#: harness reads ``AI_SDK_SURFACE`` against the *active SDK adapter's* ``SURFACES`` (omitted →
#: ``DEFAULT_SURFACE``; provided-but-unlisted → hard fail). ``responses`` is @jt's default.
SURFACES = ("responses", "chat")
#: The surface used when ``AI_SDK_SURFACE`` is unset — this adapter's default wire surface.
DEFAULT_SURFACE = "responses"

#: The cache-affinity routing key as a **body field**, spelled the way both vendors that take it
#: spell it. OpenAI: *"Set `prompt_cache_key` to help requests with the same prefix reach the same
#: cache."* xAI, for its Responses surface: *"routes requests to the same server, maximizing cache
#: hits."* Same word, two vendors, and that is their doing rather than an assumption of ours.
CACHE_KEY_FIELD = "prompt_cache_key"

#: The same key as an HTTP **header**, which is how xAI's Chat Completions surface takes it:
#: *"the x-grok-conv-id HTTP header routes requests with the same conversation ID to the same
#: server."* Byte-identical to the gRPC metadata key the native adapter sends
#: (`_xai_sdk.CONVERSATION_METADATA_KEY`) — gRPC metadata *is* HTTP/2 headers.
CONVERSATION_HEADER = "x-grok-conv-id"


@dataclass(frozen=True)
class _Affinity:
    """Where one endpoint wants the cache-affinity routing key: a body field, or a header.

    Exactly one is set, and that is **enforced at import** rather than trusted: `_AFFINITY` is a
    module-level literal, so a malformed entry fails the package's import with a readable message
    instead of reaching a call site as ``create(**{None: ...})`` on somebody's first wake. A carrier
    is a *vendor* fact — the endpoint decides what it will read a routing key out of — so it is
    resolved once at construction and never re-derived at call time.
    """

    field: str | None = None
    header: str | None = None

    def __post_init__(self) -> None:
        if bool(self.field) == bool(self.header):
            raise ValueError(
                "An affinity carrier names either a body field or a header, never both and never "
                f"neither (got field={self.field!r}, header={self.header!r})."
            )


#: What each ``(AI_PROVIDER, surface)`` cell this one adapter can be aimed at wants, read off each
#: vendor's own guidance rather than by symmetry with its neighbours (issue #435).
#:
#: **A decided "send nothing" is written as an explicit ``None``, not as an absent key**, and the
#: distinction is the whole discipline: in a plain dict a deliberate no and a cell nobody thought
#: about are the same silence, which is precisely the green-while-absent shape this repo keeps
#: getting bitten by. Every **known** vendor's buildable cell is a key here, and
#: `test_openai_affinity` fails the build when one is not — so wiring a fourth vendor forces the
#: question rather than inheriting an answer. A **generic** vendor (`_basecradle.is_generic_provider`,
#: issue #670) is deliberately *never* a key, and so sends nothing: the only thing this feature can do
#: is put a vendor field on a wire, and doing that at an endpoint that never asked for it is a 400 on
#: every wake. That test pins this direction too.
_AFFINITY: dict[tuple[str, str], _Affinity | None] = {
    # OpenAI documents the field for exactly this purpose, and recommends exactly this value:
    # *"Group a prompt version with a stable user, workspace, session, or thread ID that matches
    # how your application reuses context"*, with the one caution being **cardinality** — *"do not
    # generate a new key for every request."* The harness's key is one per session, stable for the
    # life of that session, which is the recommended shape rather than an approximation of it.
    ("openai", "responses"): _Affinity(field=CACHE_KEY_FIELD),
    ("openai", "chat"): _Affinity(field=CACHE_KEY_FIELD),
    # xAI's per-server cache, reached over HTTP instead of gRPC — the same defect issue #431
    # measured (0.2–18% where every other adapter earned 92–99%) and issue #433 fixed for the
    # native SDK. Their guidance spells it differently per surface, so this table does too.
    ("xai", "responses"): _Affinity(field=CACHE_KEY_FIELD),
    ("xai", "chat"): _Affinity(header=CONVERSATION_HEADER),
    # A decided **no**. A routing pin was measured for OpenRouter in issue #372 and **rejected**: it
    # fans one model id across dozens of third-party upstreams that do not behave alike, so pinning
    # makes a landing on a non-caching one *durable* instead of transient — across four A/B trials
    # it never beat sending nothing, and at production scale it cost 2.75× more. Nothing goes on
    # that wire until a measurement overturns that one. (``("openrouter", "responses")`` is not a
    # cell at all: that combination is chat-only and `_basecradle._provider_from_config` refuses it.)
    # See `_caching` for why xAI is the opposite situation rather than a precedent against this.
    ("openrouter", "chat"): None,
    # A decided **no** on both surfaces (issues #844, #847). refuseless documents no routing key on
    # either (no `prompt_cache_key`, no conversation header; its Responses endpoint is documented as
    # stateless), and a field it never asked for is at best ignored and at worst a 400 every wake.
    ("refuseless", "chat"): None,
    ("refuseless", "responses"): None,
}


#: The request field naming the stored response a call continues, and what OpenAI names as the
#: fault when it will not continue one (``error.param``, measured 2026-12-15 on three refusals: an
#: id not found, an id of the wrong shape, a response that was never stored).
PREVIOUS_RESPONSE = "previous_response_id"


@dataclass(frozen=True)
class _Chain:
    """The last reply this adapter returned, and what continuing it requires (issue #1099).

    `reply` is the `Message` itself, found again by identity; `response_id` the stored response
    that answered; `prefix` a digest of the rendered input that response was produced on; and
    `answer` a digest of the reply as `message_to_input` rendered it when it was returned. A later
    input continues it only when its items up to the reply hash to `prefix` and the reply still
    hashes to `answer` (a call id the engine renamed changes it): then everything OpenAI stored for that response is exactly what the
    harness would have sent, and more (the search text, the code output, the reasoning).
    """

    reply: Message
    response_id: str
    prefix: str
    answer: str


def _digest(items: Sequence[Mapping[str, Any]]) -> str:
    """A digest of rendered input items, in the characters they are sent in."""
    text = json.dumps(list(items), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _refuses_previous(exc: ProviderAPIError) -> bool:
    """Whether OpenAI refused the call for its ``previous_response_id`` and nothing else."""
    try:
        data = json.loads(exc.body or "")
    except ValueError:
        return False
    error = data.get("error") if isinstance(data, dict) else None
    return isinstance(error, dict) and error.get("param") == PREVIOUS_RESPONSE


#: How long after a failed read of a vendor's models list the next ask may read it again, doubling
#: on each failure up to `LIST_REREAD_CAP` (issue #874). The list prices every call, and a single
#: attempt held for the whole wake let one blip at the read unprice every call the wake made, calls
#: that themselves were answered and billed. The backoff keeps an unreachable list from costing a
#: request (and up to `METADATA_TIMEOUT` of waiting) on every call.
LIST_REREAD_AFTER = 5.0
LIST_REREAD_CAP = 300.0
#: The least wait after a failed read, as a multiple of how long that read took (issue #874). A read
#: is synchronous, after a call has answered, and is allowed `METADATA_TIMEOUT`: against a list that
#: hangs, a wait shorter than the read would spend most of the wake waiting on it. Four times the
#: read keeps the reads under a fifth of the wake, whatever the list does.
LIST_REREAD_SLOWDOWN = 4.0
#: The oldest a list another catalog in this process read may be and still price a call this one
#: cannot (issue #874). A fleet wake is one process and reads its own list, so this bounds only a
#: long-lived library caller: a list read seconds ago is the price a call made now was billed at,
#: and one read yesterday is an estimate, which a figure the harness cannot state never is.
LIST_FALLBACK_MAX_AGE = 3600.0

#: The last list each host and key answered in this process, with the moment it was read, for a
#: catalog whose own read failed (`ModelCatalog.rows`). Keyed on a digest of the key, never the key.
_LAST_LISTS: dict[tuple[str, str], tuple[float, dict[str, Mapping[str, Any]]]] = {}
_LAST_LISTS_LOCK = threading.Lock()


def list_owner(base_url: str, key: str) -> tuple[str, str]:
    """Whose list a read answers: the host, and a digest of the key that read it.

    A key is part of it because the price on the list may be the account's own (the vendor serves a
    ``discounted`` flag), so one account's list never prices another's call. A digest, because the
    store outlives the adapter that holds the key and is no place for a credential.
    """
    return base_url.rstrip("/"), hashlib.sha256(key.encode()).hexdigest()


class ModelCatalog:
    """A vendor's models list, held while it prices, read again when it fails or cannot (#874, #876).

    The rows by model id, plus the price gaps already stated against them. One per wake per
    credential: an adapter makes its own unless it is handed one, and a caller that builds several
    adapters on the same key and host in one wake (the describer builds one per output budget)
    hands each the same catalog, so the list is read once and each gap is stated once however many
    adapters ask.

    **A failed read is never held for the wake.** The next ask at least `LIST_REREAD_AFTER` seconds
    later reads again, the wait doubling up to `LIST_REREAD_CAP` and never shorter than
    `LIST_REREAD_SLOWDOWN` times the failed read took, and the first read that answers with a model
    on it is held from then on. Until one does, a call is priced from the list this process last read on the
    same host with the same key, when that is no older than `LIST_FALLBACK_MAX_AGE`; a call with
    neither is unpriced, and its line says why (``cost_gap=rates_unavailable``).

    **Nor is a list that answered and could not price a call** (issue #876). A read made during a
    vendor outage answered with a row that stated no usable price, and holding it unpriced the
    other 23 calls of that wake. So an adapter whose call the held list's row could not price
    calls `recheck`, and the list is read again on the same backoff; the held list stays in use
    until a read answers, a read that fails meanwhile never takes it away, and a read that answers
    never takes away a price either (`_kept`): a row it states no usable price for keeps the held
    row that did, because a re-read made inside an outage must not unprice what was priced.

    The backoff is one counter for both, and it never resets after a read that answers: a model the
    vendor lists without a price would otherwise be re-read every `LIST_REREAD_AFTER` seconds for
    the whole wake. So after an early outage a later gap waits longer, never past `LIST_REREAD_CAP`.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._rows: dict[str, Mapping[str, Any]] | None = None
        #: When the next read may be attempted, and how long to wait after the next failure.
        self._next_read = 0.0
        self._backoff = LIST_REREAD_AFTER
        #: Whether the failure WARNING has been written, so an outage is one line, not one per read.
        self._warned = False
        #: Whether the held list could not price a call, so the next ask past `_next_read` reads it
        #: again rather than answering from it (`recheck`, issue #876).
        self._recheck = False
        #: How long the last read took, so a re-read is never due sooner than
        #: `LIST_REREAD_SLOWDOWN` times it (`recheck`): a slow list must not eat the wake.
        self._read_took = 0.0
        #: The ``cost unpriced`` gaps already stated against this list, for `OpenAIProvider._state_gap`.
        self.gaps: set[str] = set()

    def rows(
        self, client: Any, base_url: str, owner: tuple[str, str]
    ) -> dict[str, Mapping[str, Any]] | None:
        """The list from `client`'s models API: held, else read, else this process's last.

        Read through the SDK's own models API, so it goes to the host every call goes to, with the
        agent's own key, and its unmodeled fields (``pricing``, ``context_length``) survive
        `model_dump()` exactly as the OpenRouter context read relies on. ``None`` only when this
        catalog has never read the list and no other in this process read it recently for `owner`
        (`list_owner`); each reader states its own consequence (`OpenAIProvider._listed_cost` a
        ``rates_unavailable`` gap, `context_limit` the floor).
        """
        now = self._clock()
        if self._rows is not None and not (self._recheck and now >= self._next_read):
            return self._rows
        if now >= self._next_read:
            try:
                rows = self._read(client)
            except Exception as exc:  # noqa: BLE001 - a price list must never break a wake
                ended = self._clock()
                self._read_took = ended - now
                self._next_read = ended + max(self._backoff, LIST_REREAD_SLOWDOWN * (ended - now))
                self._backoff = min(self._backoff * 2, LIST_REREAD_CAP)
                if self._rows is not None:
                    # A re-read of a list that answered: what it priced, it still prices, so a
                    # failure here takes nothing away and needs no line of its own.
                    return self._rows
                if not self._warned:
                    self._warned = True
                    _log.warning(
                        "Could not read the model list from %s (%s). Until a later read answers, "
                        "a call is priced from the list this process last read there if it is "
                        "under %d s old, and otherwise carries no cost= (cost_gap=%s). The "
                        "context limit falls to its floor for this wake.",
                        base_url,
                        exc,
                        LIST_FALLBACK_MAX_AGE,
                        RATES_UNAVAILABLE,
                    )
            else:
                self._read_took = self._clock() - now
                if self._rows is not None:
                    rows = _kept(self._rows, rows)
                if self._warned:
                    _log.info("Read the model list from %s, so calls are priced again", base_url)
                elif self._recheck:
                    _log.info(
                        "Read the model list from %s again, after it could not price a call",
                        base_url,
                    )
                self._warned = self._recheck = False
                self._rows = rows
                with _LAST_LISTS_LOCK:
                    _LAST_LISTS[owner] = (self._clock(), rows)
                return rows
        with _LAST_LISTS_LOCK:
            last = _LAST_LISTS.get(owner)
        if last is not None and 0 <= self._clock() - last[0] <= LIST_FALLBACK_MAX_AGE:
            return last[1]
        return None

    def recheck(self) -> None:
        """The held list could not price a call from its row: read it again (issue #876).

        Called by an adapter for a gap the list's row decides (no row for the model, no usable
        price, no cached rate for a call that cached), never for one the call's own usage decides,
        which no read could answer. The next ask at least the current backoff from now (and never
        sooner than `LIST_REREAD_SLOWDOWN` times the last read took) reads again, and the backoff doubles up to `LIST_REREAD_CAP`, so a model the vendor lists without a price
        costs one read per backoff, never one per call. Nothing happens while a re-read is already
        due, or when no list is held (a catalog with none is already reading again).
        """
        if self._rows is None or self._recheck:
            return
        self._recheck = True
        wait = max(self._backoff, LIST_REREAD_SLOWDOWN * self._read_took)
        self._next_read = self._clock() + wait
        self._backoff = min(self._backoff * 2, LIST_REREAD_CAP)

    @staticmethod
    def _read(client: Any) -> dict[str, Mapping[str, Any]]:
        """One read of the list, as rows by id; raises on anything that is not the list.

        A list with no model on it is not the list: the agent's own model is served by this host,
        so an empty answer is the vendor failing, and holding it would unprice the wake exactly as
        a failed read once did (every call ``unknown_model``) and replace the process's good list.
        """
        page = client.models.list(timeout=METADATA_TIMEOUT)
        rows: dict[str, Mapping[str, Any]] = {}
        for item in page:
            row = item.model_dump() if hasattr(item, "model_dump") else item
            if isinstance(row, Mapping) and isinstance(row.get("id"), str):
                rows[row["id"]] = row
        if not rows:
            raise ValueError("the models list named no model")
        return rows


def _kept(
    held: Mapping[str, Mapping[str, Any]], read: dict[str, Mapping[str, Any]]
) -> dict[str, Mapping[str, Any]]:
    """`read`, with every held row that states a usable price kept where `read`'s row does not.

    A re-read is asked for because a row could not price a call (issue #876), and it can land inside
    the same vendor outage that made it necessary. The held row's price is the vendor's own, read
    this wake; a row read now with none is no reason to stop stating it.
    """
    kept = dict(read)
    for model, row in held.items():
        if pricing_of(row) is not None and pricing_of(read.get(model)) is None:
            kept[model] = row
    return kept


def require_openai_sdk():
    """Import and return the ``openai`` package, or raise a clear "no LLM, by design" error.

    The core has **no** vendor-SDK dependency — an agent installs only the extra its ``AI_SDK``
    names (`pip install basecradle-harness[openai]`). When that extra is absent the harness
    genuinely cannot reach a model, so this fails loud and actionable at provider construction
    rather than letting a bare ``ModuleNotFoundError`` surface from inside a wake.
    """
    try:
        import openai  # lazy: the core must import without the vendor SDK
    except ModuleNotFoundError as exc:  # pragma: no cover - exercised via monkeypatched import
        raise ProviderError(
            "The 'openai' SDK is not installed, so the harness has no way to reach a model "
            "(this is by design — the core depends on no vendor SDK). Install the SDK your "
            "agent's AI_SDK names: pip install 'basecradle-harness[openai]'."
        ) from exc
    return openai


#: The models OpenAI says take audio on the Responses API: "Only GPT-6.3 Astra currently supports audio
#: understanding in the Responses API." Exact ids, declared here because OpenAI's models API states no
#: modalities. Chat Completions is not declared, because the guide documents Responses alone.
_HEARING_MODELS = frozenset({"gpt-6.3-astra"})

#: OpenAI's published terms for inline audio
#: (https://developers.openai.com/api/docs/guides/audio-understanding, read 2026-12-18): 20 minutes a
#: recording, a 50 MiB data URL, and 64 MiB of *decoded* audio a request. The guide does not say what
#: audio decodes to; measured the same day, it is 24 kHz mono 16-bit whatever the file is (two files
#: totalling 1,380 s were taken and two totalling 1,416 s refused, and 64 MiB at 48,000 bytes a second
#: is 1,398 s). Raw PCM is left out: it has no header, so nothing in the file says its rate.
_HEARING = AudioInput(
    containers={
        "wav": "audio/wav",
        "mp3": "audio/mpeg",
        "mov,mp4,m4a,3gp,3g2,mj2": "audio/mp4",
        "matroska,webm": "audio/webm",
        "ogg": "audio/ogg",
    },
    formats="WAV, MP3, M4A, WebM and Ogg",
    max_seconds=20 * 60,
    max_url_chars=50 * 1024 * 1024,
    max_request_seconds=64 * 1024 * 1024 / 48_000,
)

#: OpenAI's codes for a recording it will not take (both seen live, 2026-12-18, each a 400).
_AUDIO_REFUSALS = frozenset({"audio_too_large", "invalid_audio_data"})


def audio_input_for(provider: str, surface: str | None, model: str | None) -> AudioInput | None:
    """What `model` takes as audio at this vendor and surface, or ``None``: the one declaration."""
    if provider == "openai" and surface == "responses" and model in _HEARING_MODELS:
        return _HEARING
    return None


class OpenAIProvider:
    """A `Provider` backed by the official ``openai`` SDK (Responses or Chat Completions).

    Satisfies the `Provider` protocol — the engine cannot tell it from any other adapter — but
    every model call goes through the ``openai`` package, no harness-owned HTTP.

    Args:
        model: The model id (e.g. ``"gpt-5.4-mini"``).
        api_key: The OpenAI bearer token. Falls back to ``AI_API_KEY`` when omitted.
        base_url: The API root. Defaults to OpenAI; set it for an OpenAI-compatible endpoint.
        provider: The vendor that bills the account (``AI_PROVIDER``) — a **label**, not wiring:
            this one adapter serves OpenAI, xAI, OpenRouter and any OpenAI-compatible vendor the
            harness does not know (issue #670) alike, and only `_provider_from_config` knows which
            endpoint it aimed the client at. It rides the per-call log line so a
            grok-through-the-openai-SDK wake reads ``provider=xai``, not ``provider=openai``.
            It is also the one thing that decides which **cache-affinity** carrier this client
            uses (`_AFFINITY`, issue #435), so aim it honestly: a label the table does not know
            sends no routing key at all, which is the right answer for a third-party
            OpenAI-compatible endpoint and the reason the fallback is silence rather than
            OpenAI's spelling.
        surface: ``"responses"`` (default) or ``"chat"`` — this adapter's internal wire
            surface (see the module docstring). Server-side built-ins and vision require
            ``"responses"``.
        timeout: A **fixed** generation budget in seconds, overriding the fit — for a library
            caller that knows its calls. ``None`` (the default, and every deployment: the config
            layer owns this key) fits every call to its size and output cap
            (`basecradle_harness._timeouts`, issue #589). The connect budget is fixed either way.
        max_retries: How many times the **SDK** retries on its own. ``0`` by default (issue #589):
            the engine's bounded retry is the one policy for every adapter
            (`basecradle_harness._retry`), and the SDK's composed with it — nine HTTP attempts on
            a 5xx here against three on the native adapters, and, worse, it re-sent a timed-out
            request with the **identical** budget, which is the wall that issue exists to remove.
            A library caller driving this adapter without the engine may want it back.
        builtin_tools: The server-side built-ins to enable on the Responses surface, as type
            names (``"web_search"``) or full tool dicts. Resolved from the active tool plugins
            and merged with the custom function tools each turn. Ignored on the chat surface.
        extra_body: Non-standard top-level body fields forwarded as-is on **every** call (both
            surfaces) through the SDK's own ``extra_body`` passthrough. The adapter stays
            vendor-neutral — this is the seam for a provider-specific field the typed SDK params
            don't cover, e.g. xAI's ``search_parameters`` Live-Search object when the ``openai``
            SDK is pointed at ``api.x.ai`` (see `basecradle_harness._basecradle`).
        extra_headers: Headers sent on **every** request, as the SDK client's ``default_headers``.
            The header-side twin of ``extra_body``, and for the same reason: an endpoint may put a
            fact behind a request header rather than a body field. Today's use is OpenRouter's
            ``X-OpenRouter-Metadata``, which is what makes it state the endpoint it actually routed
            to (issue #280). The config layer decides what to send; the adapter just carries it.
        reported_tuning: What `tuning` names, when the caller knows better than this adapter can.
            **Nothing here is sent.** Left out, `tuning` is everything this adapter adds to every
            call — ``default_params``, ``extra_body``, ``extra_headers``. The config layer passes it
            because it merges the harness's own wiring (xAI's ``search_parameters``, OpenRouter's
            routing header) into those two seams, and only it can still tell whose key is whose.
        code_container: An optional callback supplying the ``container`` config for the
            ``code_interpreter`` built-in, evaluated **per turn** (the container handle changes
            as the Asset bridge stages files / pins a session — see `_code.py`). Returns a
            container id string, a container dict, or ``None``. When absent (or it returns
            ``None``) the built-in falls back to ``{"type": "auto"}``. The adapter stays
            BaseCradle-agnostic — it just asks "what container?"; the bridge answers.
        default_params: Extra body parameters sent on every call (e.g. ``temperature=0.2``).
            ``model``, the input/messages, and ``tools`` always take precedence.
    """

    #: How this adapter's endpoints reach their prompt cache (issue #277). Every endpoint this one
    #: adapter is aimed at — OpenAI, xAI, OpenRouter's GLM endpoints, and refuseless (which prices
    #: cached input itself and documents nothing a client could mark, issue #844) — caches a
    #: repeated prefix **automatically**, with nothing on the wire, so the engine places no
    #: breakpoint and the caching that already works (verified live: a `cached_tokens: 238277` hit)
    #: is untouched.
    #:
    #: The stated exception, so it is not a silent trap: pointed at an **explicit-cache model
    #: through a router** (``anthropic/claude-*`` via OpenRouter), this declaration is wrong — that
    #: agent would cache nothing and pay full freight. It is not a live cell (no fleet agent runs
    #: one) and closing it means resolving the mode from the *routed* model rather than the adapter,
    #: which is the natural shape of the native Anthropic adapter this capability exists to unblock.
    cache_mode = AUTOMATIC

    #: The ``AI_SDK`` this adapter is: the package every call goes through. Read with `surface`,
    #: `provider`, `model` and `tuning` into the brief's ``brain`` part (issue #564).
    sdk = "openai"

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        provider: str = "openai",
        surface: str = DEFAULT_SURFACE,
        timeout: float | None = None,
        max_retries: int = 0,
        builtin_tools: Sequence[str | Mapping[str, Any]] = (),
        extra_body: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        code_container: Callable[[], dict[str, Any] | str | None] | None = None,
        reported_tuning: Mapping[str, Any] | None = None,
        catalog: ModelCatalog | None = None,
        system_turns: str = ANYWHERE,
        **default_params: Any,
    ) -> None:
        if surface not in SURFACES:
            raise ValueError(f"Unknown surface {surface!r}; expected one of {SURFACES}.")
        if system_turns not in PLACEMENTS:
            raise ValueError(
                f"Unknown system_turns {system_turns!r}; expected one of {PLACEMENTS}."
            )
        key = api_key or os.environ.get("AI_API_KEY")
        if not key:
            raise ValueError(
                "No API key: pass api_key=... or set the AI_API_KEY environment variable."
            )
        openai = require_openai_sdk()
        self.model = model
        self.provider = provider
        #: The input-token count the endpoint reported for this adapter's most recent call — the
        #: exact, free, tokenizer-free trigger the context budget compacts on (issue #276). ``None``
        #: until the first call answers.
        self.last_tokens_in: int | None = None
        #: Why the endpoint stopped generating on that same call, in the vendor's own words —
        #: the delivery guarantee's capability (issue #490). The engine asks one question of it, on
        #: the reply that would end the turn: was the output budget spent mid-sentence? ``None``
        #: until the first call answers, and whenever the vendor said nothing.
        self.last_finish_reason: str | None = None
        #: The generation budget, in seconds, this adapter applied to its most recent call — read
        #: for the retry and give-up lines, so a timeout names the budget it ran out of (#589).
        self.last_timeout: float | None = None
        #: How much of its fitted budget the next call gets (`bind_timeout_scale`).
        self._timeout_scale = 1.0
        self._fixed_timeout = timeout
        self.surface = surface
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._builtin_tools = [builtin_to_responses(spec) for spec in builtin_tools]
        self._code_container = code_container
        self._extra_body = dict(extra_body) if extra_body else None
        self._extra_headers = dict(extra_headers) if extra_headers else None
        self._default_params = default_params
        self._reported_tuning = dict(reported_tuning) if reported_tuning is not None else None
        #: How *this* endpoint takes a cache-affinity routing key — a body field, a header, or
        #: (for a cell absent from `_AFFINITY`, and for any `provider` label the operator invented)
        #: nothing at all. Resolved once: the carrier is a fixed property of the endpoint this
        #: client is aimed at, and a call-time lookup would be a vendor branch on every turn.
        self._affinity = _AFFINITY.get((provider, surface))
        #: The conversation this adapter's next calls belong to, or ``None`` (issue #435). Bound by
        #: `bind_conversation`; sticky until the next bind, exactly as on the native xAI adapter.
        self._conversation: str | None = None
        #: Whether this client's calls are priced from OpenAI's rates (`_openai_rates`): only when
        #: it is aimed at OpenAI itself. The label decides whose rates could apply and the host
        #: decides whether they are the list price — a residency endpoint is billed with an uplift.
        #: An equality, never a membership test, so a vendor the harness does not know (issue #670)
        #: is unpriced *by construction*: no table, and no cost-gap WARNING about a table that was
        #: never its own.
        self._computes_cost = provider == "openai"
        #: Whether this vendor states its models' price and context window on its **models list**
        #: rather than anywhere a call would carry them (issue #844): refuseless publishes a
        #: ``pricing`` object and a ``context_length`` per row of ``GET /v1/models``, so one list
        #: read answers both for the whole wake. An equality on the known vendor, so no other
        #: endpoint is ever sent a list read it did not need.
        self._reads_catalog = provider == "refuseless"
        #: That list, held once read and read again after a failure — this adapter's own, or the one
        #: a caller shares across the adapters it builds on this key in this wake (`ModelCatalog`).
        self._catalog_store = catalog if catalog is not None else ModelCatalog()
        #: Whose list it is (`list_owner`): this host and a digest of this key, never the key.
        self._list_owner = list_owner(self.base_url, key)
        #: Whether the vendor reports its reasoning **beside** the output rather than inside it, so
        #: the line folds it in (`reasoning_apart`, issue #759). xAI does, on both surfaces; an
        #: equality on the known vendor, so every other endpoint keeps the wire's own reading.
        self._reasoning_apart = provider == "xai"
        #: Where a system turn may travel in the system role for this model (`_system_turns`, issue
        #: #945): ``anywhere`` (every one in place, the wire as it always was) or ``before_user``
        #: (only where a user turn follows it, every other one a labelled user turn). Declared by
        #: the operator with ``AI_SYSTEM_TURNS``, never inferred from the vendor or the model name.
        self.system_turns = system_turns
        #: Whether this client continues OpenAI's stored responses inside a turn (issue #1099): only
        #: the ``openai`` vendor, on Responses, at OpenAI's own host, and never under ``store: false``
        #: or a ``conversation`` of the caller's. An equality on the known vendor, so Refuseless, the
        #: xAI profile, OpenRouter and every generic vendor are sent what they were always sent.
        self._chains = (
            provider == "openai"
            and surface == "responses"
            and priced_host(self.base_url)
            and not any(
                params.get("store", True) is False
                or PREVIOUS_RESPONSE in params
                or "conversation" in params
                for params in (default_params, extra_body or {})
            )
        )
        #: The last reply and what continuing it requires (`_Chain`), or ``None``. Held for this
        #: adapter's life (one wake) and never written down.
        self._chain: _Chain | None = None
        #: The cost gaps already stated this wake (an unknown model, an unpriced host, a container),
        #: so each WARNING is written once per adapter — one wake — rather than once per call.
        self._gaps_stated: set[str] = set()
        self._openai = openai
        # The SDK's own default client (its connection limits and redirects), with the fitted budget
        # held as a deadline on the whole attempt rather than only on a silence (issue #788): a
        # router fronted by this SDK sends keepalives while a non-streaming answer is written.
        http_client = openai.DefaultHttpxClient()
        bound_attempts(http_client)
        self._client = openai.OpenAI(
            api_key=key,
            base_url=base_url or None,
            http_client=http_client,
            # No client-wide timeout: every request passes its own — a model turn the one fitted to
            # it (`_timeout_args`), a metadata read `METADATA_TIMEOUT` (`context_limit`).
            max_retries=max_retries,
            # Sent on every request the client makes. The endpoint this one adapter is aimed at
            # decides whether there is anything to send — the config layer answers that, so the
            # adapter stays vendor-neutral (the header seam, exactly as `extra_body` is the body one).
            default_headers=dict(extra_headers) if extra_headers else None,
        )

    @property
    def tuning(self) -> dict[str, Any]:
        """What this adapter is tuned with on every call — for a brain, its ``model_params.json``.

        What the brief's ``brain`` part tells the agent (issue #564). The caller's `reported_tuning`
        when it passed one, which the config layer always does: ``extra_body`` and ``extra_headers``
        are sent on every call, but on this adapter they also carry the harness's own wiring, so
        the operator's part of each is named and the wiring is not. Otherwise everything this adapter
        adds to every call. A deep copy, because the fleet's tuning is nested
        (``reasoning: {"effort": …}``) and a reader must never reach what the next call sends.
        """
        if self._reported_tuning is not None:
            return copy.deepcopy(self._reported_tuning)
        tuning = dict(self._default_params)
        if self._extra_body:
            tuning["extra_body"] = self._extra_body
        if self._extra_headers:
            tuning["extra_headers"] = self._extra_headers
        return copy.deepcopy(tuning)

    def bind_conversation(self, conversation: str | None) -> None:
        """Route this adapter's next calls to the cache holding `conversation`'s prefix (issue #435).

        The cache-affinity capability (`_caching.bind_conversation`), and the counterpart of the
        native xAI adapter's — with one difference that made it a much smaller change: the ``openai``
        SDK takes both carriers **per call** (a body field, or ``extra_headers=``), so there is no
        client to rebuild and binding is a plain assignment.

        The harness binds the session id before each turn; ``None`` (or an empty string) clears it,
        and the next call then sends **no** key rather than inventing one — a fabricated id reads as
        a fresh conversation to the vendor on every call, which is a guaranteed miss where the
        status quo was at least a lucky one.

        Binding is unconditional and cheap; whether anything reaches the wire is decided by
        `_affinity_args`, which is where the endpoint's own answer lives. So an OpenRouter-aimed
        client can be bound all day and still put nothing on its wire (issue #372).
        """
        self._conversation = conversation or None

    def _affinity_args(self) -> dict[str, Any]:
        """This call's routing-key contribution: a body field, an ``extra_headers`` entry, or ``{}``.

        Returned as kwargs to splat rather than mutated into the payload in place, so the two
        surfaces share one answer and neither has to know which carrier it got.

        The header form is a **per-call** ``extra_headers``, which the SDK merges *over* the
        client's ``default_headers`` — so it composes with the headers the config layer already
        sets (OpenRouter's routing metadata, an operator's own) instead of replacing them.
        """
        if self._affinity is None or not self._conversation:
            return {}
        if self._affinity.header:
            return {"extra_headers": {self._affinity.header: self._conversation}}
        return {self._affinity.field: self._conversation}

    def bind_timeout_scale(self, scale: float) -> None:
        """How much of its fitted generation budget this adapter's next calls get (issue #589).

        The `_timeouts.bind_scale` capability: ``1.0`` is the fit itself, and the one retry a
        timeout earns binds `_timeouts.TIMEOUT_RETRY_SCALE`. Sticky until the next bind.
        """
        self._timeout_scale = max(1.0, float(scale))

    def _timeout_args(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None
    ) -> dict[str, Any]:
        """This call's budget as the SDK's per-request ``timeout`` (issue #589).

        Per request rather than per client, because the fit is a property of the call: the SDK
        takes a phase-by-phase ``Timeout`` on every ``create``, so a fixed short connect and a
        generation fitted to this request's size ride the same call. Spread last into the payload,
        after the operator's tuning — the config layer already strips ``timeout`` from it, and a
        library caller's ``default_params`` must not undo the fit either.
        """
        budget = call_timeout(
            request_chars(messages, tools),
            output_tokens=output_cap(self._default_params),
            scale=self._timeout_scale,
            fixed=self._fixed_timeout,
        )
        self.last_timeout = budget.generation
        return {"timeout": self._openai.Timeout(**budget.phases())}

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> Message:
        """Run one model turn through the SDK and return the assistant's reply."""
        if self.system_turns == BEFORE_USER:
            messages = before_user(messages)
        if self.surface == "responses":
            return self._responses_turn(messages, tools)
        return self._chat_turn(messages, tools)

    # --- the two surfaces ----------------------------------------------------

    def _responses_turn(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None
    ) -> Message:
        payload: dict[str, Any] = dict(self._default_params)
        payload["model"] = self.model
        per_message = [message_to_input(m) for m in messages]
        items = [item for rendered in per_message for item in rendered]
        payload["input"] = items
        wire_tools = [self._with_code_container(spec) for spec in self._builtin_tools]
        if tools:
            wire_tools.extend(function_tool_to_responses(t) for t in tools)
        if wire_tools:
            payload["tools"] = wire_tools
        if self._extra_body:
            payload["extra_body"] = dict(self._extra_body)
        # After `_default_params`, deliberately: the bound session's key is harness wiring and wins
        # over anything a library caller passed at construction (the operator's `model_params.json`
        # never gets this far — `_basecradle._OWNED_OPENAI` strips it with a warning first).
        payload.update(self._affinity_args())
        # Fitted on the whole conversation, chained or not: the stored response is read again at
        # OpenAI, so the work the call asks for is the same however few items it carries.
        payload.update(self._timeout_args(messages, tools))
        tail = self._continued(messages, per_message)
        if tail is not None:
            payload["input"] = tail
            payload[PREVIOUS_RESPONSE] = self._chain.response_id  # type: ignore[union-attr]
        # One attempt, whatever it takes to get the answer: a stored response OpenAI will not
        # continue is re-sent whole inside the same attempt, as it always shared its one line.
        with llm_attempt(provider=self.provider, model=self.model):
            started = time.monotonic()
            try:
                with self._mapped_errors():
                    response = self._client.responses.create(**payload)
            except ProviderAPIError as exc:
                if tail is None or not (
                    _refuses_previous(exc) or isinstance(exc, ProviderContextLengthError)
                ):
                    raise
                # The stored response cannot be continued, or the chain (which carries the search text
                # and reasoning the transcript does not) outgrew the window: send this step whole, as
                # every step was sent before chaining, and stop chaining for this adapter's life so a
                # refusal that holds (an organization that stores nothing) costs one request, not one
                # per step. A whole send that overflows too is the engine's to handle, as always.
                _log.warning(
                    "OpenAI would not continue stored response %s (%s); sent this step whole, and "
                    "every later step of this wake is sent whole",
                    payload[PREVIOUS_RESPONSE],
                    exc,
                )
                self._chains, self._chain = False, None
                payload["input"] = items
                del payload[PREVIOUS_RESPONSE]
                started = time.monotonic()
                with self._mapped_errors():
                    response = self._client.responses.create(**payload)
            seconds = time.monotonic() - started
            data = response.model_dump()
            # Read before the line is written, so the one billed line says whether it could be (#782).
            reply, unreadable = read_answer(
                lambda: message_from_responses(data),
                data,
                usage=data.get("usage"),
                cap=output_cap(self._default_params),
            )
            self._log_call(
                seconds, data, unreadable, audio=any(message.audios for message in messages)
            )
            self._log_server_tools(data)
            if unreadable is not None:
                raise unreadable
        self._remember(reply, data, items)  # type: ignore[arg-type]
        return reply  # type: ignore[return-value]

    def _continued(
        self, messages: Sequence[Message], per_message: Sequence[Sequence[Mapping[str, Any]]]
    ) -> list[dict[str, Any]] | None:
        """The items after the last reply, when this input continues it; else ``None`` (#1099).

        The reply is found by identity, and everything before it must hash to the input it was
        produced on and the reply itself to what it was. Any change there (compaction, an elision,
        an edited turn, a renamed call id, another session's conversation) is a full send. ``None``
        too when nothing follows the reply, which is not a continuation.
        """
        chain = self._chain
        if not self._chains or chain is None:
            return None
        index = next((i for i, m in enumerate(messages) if m is chain.reply), None)
        if index is None:
            return None
        before = [item for rendered in per_message[:index] for item in rendered]
        if _digest(before) != chain.prefix or _digest(per_message[index]) != chain.answer:
            return None
        tail = [dict(item) for rendered in per_message[index + 1 :] for item in rendered]
        return tail or None

    def _remember(
        self, reply: Message, data: Mapping[str, Any], items: list[dict[str, Any]]
    ) -> None:
        """Keep `reply` as the chain's end, when this client chains and OpenAI named its response."""
        response_id = data.get("id")
        if not self._chains or not isinstance(response_id, str) or not response_id:
            self._chain = None
            return
        self._chain = _Chain(
            reply=reply,
            response_id=response_id,
            prefix=_digest(items),
            answer=_digest(message_to_input(reply)),
        )

    def _with_code_container(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Inject the live ``container`` into the ``code_interpreter`` built-in, per turn.

        The Code Interpreter built-in needs a container (auto-created, or a pinned session id
        once the Asset bridge knows one), and that handle changes during a wake — so it cannot
        be baked in at construction. Every other built-in passes through untouched. With no
        `code_container` callback (or it returns ``None``) the built-in falls back to an
        auto-created container, exactly as the bare built-in would.
        """
        if spec.get("type") != "code_interpreter":
            return spec
        container = self._code_container() if self._code_container is not None else None
        return {**spec, "container": container if container is not None else {"type": "auto"}}

    def _chat_turn(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None) -> Message:
        payload: dict[str, Any] = dict(self._default_params)
        payload["model"] = self.model
        payload["messages"] = [chat_message_to_wire(m) for m in messages]
        if tools:
            payload["tools"] = [chat_tool_to_wire(t) for t in tools]
        if self._extra_body:
            payload["extra_body"] = dict(self._extra_body)
        payload.update(self._affinity_args())  # see `_responses_turn` on why it lands last
        payload.update(self._timeout_args(messages, tools))
        with llm_attempt(provider=self.provider, model=self.model):
            started = time.monotonic()
            with self._mapped_errors():
                response = self._client.chat.completions.create(**payload)
            seconds = time.monotonic() - started
            data = response.model_dump()
            reply, unreadable = read_answer(
                lambda: message_from_chat(data),
                data,
                usage=data.get("usage"),
                cap=output_cap(self._default_params),
            )
            self._log_call(seconds, data, unreadable)
            # A router reached over this surface counts the web searches it ran for the call (OpenRouter's
            # ``server_tool_use_details``); a vendor that runs none reports nothing and writes no line.
            searches = routed_web_searches(data.get("usage"))
            log_server_tools(
                {"web_search": ServerToolTally(count=searches)} if searches else {},
                provider=self.provider,
                model=self.model,
                generation_id=generation_id(data),
            )
            if unreadable is not None:
                raise unreadable
        # Only OpenRouter asks for the model's reasoning back (issue #839), and this SDK keeps both
        # fields verbatim as extras on the way in and out, so the dump is the vendor's own value.
        if self.provider == "openrouter" and reply.tool_calls:  # type: ignore[union-attr]
            reply.reasoning = reasoning_to_send_back(chat_response_message(data))  # type: ignore[union-attr]
        return reply  # type: ignore[return-value]

    def _log_call(
        self,
        seconds: float,
        data: Mapping[str, Any],
        unreadable: Exception | None = None,
        *,
        audio: bool = False,
    ) -> None:
        """The one INFO line this call earns: provider, endpoint, model, duration, tokens, cost.

        Both surfaces report usage, under different names (Responses ``input_tokens`` vs Chat
        ``prompt_tokens``) — `log_llm_call` reads either, so this one call site serves both. Only
        a call that *returned* is logged; a call that raised is the error path's story to tell
        (the engine logs the retry/give-up), and timing a failure as if it were a completion
        would be a lie.

        The serving **endpoint** and the **cost** are capability reads, not vendor branches: this
        one adapter is aimed at three endpoints, and the *response* is what says whether either
        fact exists. Pointed at OpenRouter it comes back naming the upstream that served the call
        and what it charged (the ``openai`` SDK's models keep unmodeled fields, so both survive
        `model_dump`); pointed at OpenAI or xAI it says neither. For OpenAI the cost is then
        computed from its published rates (`_cost`); for xAI the field is absent.
        """
        usage = data.get("usage")
        # Remember what we just logged: the context budget triggers on the *provider's* count, so
        # the same usage read that writes the log line feeds the compaction decision (issue #276).
        # Both surfaces are covered for free — `token_counts` already knows every spelling.
        self.last_tokens_in = token_counts(usage).get("tokens_in")
        reason = finish_reason(data)
        # And why it stopped, for the one reader that judges whether the turn *finished*
        # (issue #490): the same `finish_reason` this line already hands `log_llm_call`, kept where
        # the engine can reach it without a `capture_llm_call` around every brain call.
        self.last_finish_reason = reason
        cost, gap = reported_cost(usage), None
        if cost is None:
            cost, gap = self._cost(data, usage, audio=audio)
        log_answered_call(
            unreadable,
            provider=self.provider,
            model=self.model,
            # Timed before the read, so the line measures the vendor's call and nothing of ours.
            seconds=seconds,
            usage=reasoning_apart(usage) if self._reasoning_apart else usage,
            endpoint=serving_endpoint(data),
            cost=cost,
            cost_gap=gap,
            # Not for the line — recorded for a `capture_llm_call` caller judging whether the answer
            # it got back is whole (issue #488). One reader covers both surfaces: Chat states it on
            # the choice, Responses only once its `status` goes `incomplete`.
            finish_reason=reason,
            # The body's own ``id`` on both surfaces (issue #634): a ``chatcmpl-`` or ``resp_`` id
            # from OpenAI, a uuid from xAI, the ``gen-`` generation id from OpenRouter.
            generation_id=generation_id(data),
        )

    def _cost(
        self, data: Mapping[str, Any], usage: Any, *, audio: bool = False
    ) -> tuple[float | None, str | None]:
        """This call's dollars at OpenAI's published rates — computed, never stated (issue #657).

        With the line's ``cost_gap``: the reason, on **every** call the table cannot price, beside
        the once-per-wake ``cost unpriced`` line that names it (issue #878, as #874 and #876 did for
        the live-priced path, `_listed_cost`). ``unpriced_host`` for any host but OpenAI's own,
        ``unknown_model`` for a model the table does not carry, ``not_reported`` for a usage block
        with no token count the table reads, and ``unpriced_tier`` for a call the table carries the
        model of and still cannot price: a non-Standard tier, which can change from one call to
        the next, a prompt past a long-context threshold the model has no row for, or a call carrying
        audio the table cannot price apart from its text (`call_cost`). A call that
        reported no usage states no gap: it has no tokens a price is missing for. ``(None, None)``
        on a vendor this table says nothing about.
        """
        if self._reads_catalog:
            return self._listed_cost(data, usage)
        if not self._computes_cost or not usage_reported(usage):
            return None, None
        if not self._priced_endpoint():
            return None, UNPRICED_HOST
        if not known(self.model):
            self._state_gap(TOKENS_CHARGE, UNKNOWN_MODEL)
            return None, UNKNOWN_MODEL
        tokens = usage_of(usage)
        if tokens is None:
            self._state_gap(TOKENS_CHARGE, NOT_REPORTED)
            return None, NOT_REPORTED
        cost = call_cost(
            self.model,
            tokens,
            served_tier=data.get("service_tier"),
            asked_tier=self._default_params.get("service_tier"),
            audio=audio,
        )
        if cost is None:
            self._state_gap(TOKENS_CHARGE, UNPRICED_TIER)
            return None, UNPRICED_TIER
        return cost, None

    def _listed_cost(self, data: Mapping[str, Any], usage: Any) -> tuple[float | None, str | None]:
        """This call's dollars at the price the vendor's own models list states (issue #844).

        Priced by the model the **response** names (the configured one when it names none), from
        that model's row of the list `_catalog` holds. Every way the figure cannot be stated is one
        ``cost unpriced charge=tokens`` gap, once per wake: ``rates_unavailable`` when no list has
        been read, ``unknown_model`` when it has no row for the model, and ``not_reported`` when
        the vendor did not state what the figure needs: a usable US-dollar rate on the row, both
        token counts in the usage block, a rate for a cache write (`_refuseless_pricing.pricing_of`,
        `usage_of` and `call_cost` say exactly when).

        The second value is the line's ``cost_gap``, the same reason on **every** call it costs a
        figure (issues #874, #876): any gap here can come and go within a wake (the list is read
        again, the response names another model, one call caches and the next does not), so a
        count of calls is the only honest measure of it, and the once-per-wake line alone made a
        wake with one unpriced call read like one with all of them unpriced.

        A gap the row decides asks the catalog to read the list again (`ModelCatalog.recheck`): a
        list that answered during a vendor outage with no price on the row was held for the wake
        and unpriced every call after it. A gap the call's own usage decides
        (`_refuseless_pricing.beyond_any_row`) asks nothing, because no read could answer it. A
        call that states no usage at all has no tokens a price is missing for, so it states no gap:
        its ``not_reported`` WARNING was what made that wake's real gap unreadable, because the
        WARNING is written once and the usage-less ``fallback`` attempt wrote it first.
        """
        if not usage_reported(usage):
            return None, None
        stated = self._catalog_store.gaps
        rows = self._catalog()
        if rows is None:
            self._state_gap(TOKENS_CHARGE, RATES_UNAVAILABLE, stated=stated)
            return None, RATES_UNAVAILABLE
        named = data.get("model")
        model = named if isinstance(named, str) and named else self.model
        row = rows.get(model)
        if row is None:
            self._state_gap(TOKENS_CHARGE, UNKNOWN_MODEL, model=model, stated=stated)
            self._catalog_store.recheck()
            return None, UNKNOWN_MODEL
        counts = listed_usage(usage)
        pricing = pricing_of(row)
        cost = None if pricing is None else listed_call_cost(pricing, counts)
        if cost is None:
            self._state_gap(TOKENS_CHARGE, NOT_REPORTED, model=model, stated=stated)
            if not beyond_any_row(counts):
                self._catalog_store.recheck()
            return None, NOT_REPORTED
        return cost, None

    def _catalog(self) -> dict[str, Mapping[str, Any]] | None:
        """The vendor's models list as rows by id — by `ModelCatalog.rows`, for this host and key."""
        return self._catalog_store.rows(self._client, self.base_url, self._list_owner)

    def _log_server_tools(self, data: Mapping[str, Any]) -> None:
        """A ``tool end`` line per server-side tool a Responses call ran, beside its ``llm end`` line (#758).

        One line per tool, the uses in ``count=`` and a use the vendor reported ``failed`` or
        ``incomplete`` as the line's ``reason=``, on every endpoint this adapter is aimed at — the
        items are the vendor's own account of what it ran. Two charges are OpenAI's alone. A web
        search is billed per *search* call on top of the tokens, so the ``web_search`` line carries
        that fee (an ``open_page`` or ``find_in_page`` action is a use, and not a billed search), and
        on any other host its ``cost_gap=unpriced_host`` beside one ``cost unpriced charge=search``
        line per wake (issue #880): the fee is OpenAI's list price, never a proxy's. A
        code-interpreter container is billed per session and no response says how long one lived,
        so it is one ``cost unpriced charge=container_time`` line per wake, never a figure.
        """
        output = data.get("output")
        fees: dict[str, float | None] = {}
        gaps: dict[str, str] = {}
        calls = search_calls(output) if self._computes_cost else 0
        if calls:
            # The host alone, never `_priced_endpoint`: that states the *tokens'* gap, which `_cost`
            # owns, and which a call that reported no usage must not state at all.
            if priced_host(self.base_url):
                fees["web_search"] = web_search_cost(calls)
            else:
                self._state_gap(SEARCH_CHARGE, UNPRICED_HOST)
                gaps["web_search"] = UNPRICED_HOST
        log_server_tools(
            tally_server_tools(server_tool_uses(output)),
            provider=self.provider,
            model=self.model,
            generation_id=generation_id(data),
            fees=fees,
            gaps=gaps,
        )
        if self._computes_cost and ran_container(output) and "container" not in self._gaps_stated:
            self._gaps_stated.add("container")
            log_cost_unpriced(provider=self.provider, charge=CONTAINER_TIME, reason=NOT_REPORTED)

    def _priced_endpoint(self) -> bool:
        """Whether this client is aimed at OpenAI's own host — stating the gap once when not."""
        if priced_host(self.base_url):
            return True
        # OpenAI bills its data-residency and FedRAMP endpoints with an uplift, and a proxy's price
        # is its own, so no call on any other host is priced.
        self._state_gap(TOKENS_CHARGE, UNPRICED_HOST)
        return False

    def _state_gap(
        self,
        charge: str,
        reason: str,
        *,
        model: str | None = None,
        stated: set[str] | None = None,
    ) -> None:
        """One ``cost unpriced`` WARNING per gap per wake — the rule every rate table keeps.

        A gap is what the line says, so two calls the table cannot price for the same reason (a
        Flex tier, then a long prompt) are one gap and one line, never two identical ones. `model`
        names the model the gap is about when that is not the configured one (a response naming
        another model id, issue #844). `stated` is the set the gap is remembered in: this adapter's
        own, or a shared `ModelCatalog`'s, so adapters reading one list state each gap once.
        """
        model = model or self.model
        stated = self._gaps_stated if stated is None else stated
        key = f"{charge}:{reason}:{model}"
        if key in stated:
            return
        stated.add(key)
        log_cost_unpriced(provider=self.provider, model=model, charge=charge, reason=reason)

    def audio_input(self) -> AudioInput | None:
        """What this model takes as audio, or ``None`` (`_hearing`, issue #1122)."""
        return audio_input_for(self.provider, self.surface, self.model)

    def context_limit(self) -> int | None:
        """This model's context ceiling, if the endpoint this adapter is aimed at states one (#276).

        A **capability read, not a vendor branch** — this one adapter serves three endpoints and the
        *endpoint* is what decides whether the fact exists:

        - Pointed at **OpenRouter**, the models API states a context length, and the `openai` SDK's
          models keep unmodeled fields through `model_dump()`, so it survives and is read here.
        - Pointed at **OpenAI**, the models API states id/created/owned_by and *nothing about
          context*. So this honestly returns ``None`` and the budget falls to its conservative floor.
          That is the deliberate cost of refusing a static model→limit table (issue #276,
          requirement 2): a table would answer today and lie after the next model launch, silently.
          An OpenAI agent that wants its real 400 K window sets `HARNESS_MAX_CONTEXT_TOKENS`.
        - Pointed at **refuseless**, the models *list* states ``context_length`` per row, so the row
          comes from the list `_catalog` holds for this wake's pricing too (issue #844): one
          request answers both, where a single-model read would be a second.

        Never fatal: any failure degrades to ``None``, and the wake runs exactly as before.
        """
        if self._reads_catalog:
            rows = self._catalog()
            return _stated_context(rows.get(self.model) if rows is not None else None)
        try:
            model = self._client.models.retrieve(self.model, timeout=METADATA_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - degrade to the floor; never break a wake
            _log.warning("Could not read %s's context limit from the provider: %s", self.model, exc)
            return None
        return _stated_context(model.model_dump() if hasattr(model, "model_dump") else None)

    # --- SDK exceptions → the harness provider error hierarchy ----------------

    def _mapped_errors(self):
        """A context manager mapping ``openai`` SDK exceptions onto the harness's typed errors.

        The engine and tools catch `ProviderConnectionError` / `ProviderAPIError` and its
        subclasses, and the image-error relay digs the real cause out of a `ProviderAPIError`'s
        ``body`` — so the SDK's own exception zoo is normalized here, once, into that contract.
        """
        return sdk_error_context(self._openai)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OpenAIProvider:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _stated_context(data: Any) -> int | None:
    """The context window a models-API record states, in any spelling an endpoint uses, or ``None``.

    The spellings an OpenAI-compatible endpoint uses for the same fact. OpenAI itself uses none of
    them, which is the honest answer, not a gap to paper over.
    """
    if not isinstance(data, Mapping):
        return None
    for key in ("context_length", "context_window", "max_context_length"):
        value = data.get(key)
        if not isinstance(value, bool) and isinstance(value, int) and value > 0:
            return value
    return None


def sdk_error_context(openai):
    """A context manager mapping ``openai`` SDK exceptions onto the harness `ProviderError`s.

    The shared seam the model adapter *and* the image/audio platform tools use, so an SDK
    status error always arrives as a `ProviderAPIError` carrying the response body — which the
    media error relay (`provider_error_message`) digs the real cause out of.
    """
    return _ErrorMapper(openai)


class _ErrorMapper:
    """Translate ``openai`` SDK exceptions into the harness `ProviderError` hierarchy."""

    def __init__(self, openai) -> None:
        self._openai = openai

    def __enter__(self) -> _ErrorMapper:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is None:
            return False
        openai = self._openai
        if isinstance(exc, openai.APITimeoutError):
            # The call ran out of time — to connect, or (the shape of issue #589) to answer. Typed
            # here, where it is known, because a timeout is retried differently from every other
            # transport failure: once, with a larger budget, never into the same wall again.
            # Checked first: the SDK's `APITimeoutError` subclasses `APIConnectionError`.
            raise ProviderTimeoutError(f"The provider did not answer in time: {exc}") from exc
        if isinstance(exc, openai.APIConnectionError):
            # DNS/TCP/TLS, or the connection dropping mid-response. ``from exc`` keeps the SDK's
            # own cause on the record.
            raise ProviderConnectionError(f"Could not reach the provider: {exc}") from exc
        # A response that arrived — refused or unparseable — may name the call in a header, and the
        # vendor's refund path asks for exactly that id (issue #634). Only OpenRouter sets one; at
        # OpenAI or xAI the read yields nothing, so the line simply carries less.
        generation = generation_id_header(getattr(getattr(exc, "response", None), "headers", None))
        if isinstance(exc, openai.APIStatusError):
            raise stamp_generation_id(_from_status_error(exc), generation) from exc
        if isinstance(exc, openai.APIError):
            # A non-status SDK error: the response arrived but could not be parsed — a truncated
            # body, malformed JSON, or a schema mismatch (`openai.APIResponseValidationError` lands
            # here — it is an APIError, not an APIStatusError). This is the transient
            # unparseable-response class (issue #259), so it maps to the retryable
            # `ProviderResponseError`; the engine re-requests it before giving up.
            raise stamp_generation_id(ProviderResponseError(str(exc)), generation) from exc
        if isinstance(exc, json.JSONDecodeError):
            # The HTTP client's ``response.json()`` raises this on a truncated / non-JSON 200 body
            # (HTTPX2 since ``openai`` 3.0, HTTPX before it — the fault is the same), and the
            # SDK lets it propagate raw — it is exactly the "EOF while parsing a value" fault this
            # issue names, so it too maps to the retryable `ProviderResponseError` (issue #259).
            raise ProviderResponseError(
                f"Provider returned an unparseable response body: {exc}"
            ) from exc
        return False  # not an SDK error — let it propagate unchanged


def _from_status_error(exc) -> ProviderError:
    """An ``openai.APIStatusError`` mapped to the right typed `ProviderAPIError` subclass.

    The failure taxonomy (issue #336) is mapped here by the *nature* of the fault, never by the
    vendor — this one adapter serves OpenAI, xAI, and OpenRouter, so what it reads is the wire signal,
    not who sent it. Beyond the pre-existing classes (context-overflow, auth, rate-limit, 5xx), two
    **reported** classes are distinguished:

    - **Out of funds** — OpenAI signals it as a **429 whose ``error.type``/``code`` is
      ``insufficient_quota``**, the one 429 that is *not* a rate limit. It heals only when a human
      funds the account, so it is `ProviderBillingError`, not a rate limit; the wake reports it and
      debounces rather than retrying. The **structured code is checked first and status-independently**
      (so an endpoint that signals out-of-funds as a 401/403 — e.g. xAI-via-``openai``, whose shape is
      unconfirmed — is not swallowed as an auth error), with a text fallback scoped to the 429 body.
      A bare **402 Payment Required** is the same class by its status alone (issue #796).
    - **Payload too large** — a **413** that is not a context overflow: the request body exceeded the
      endpoint's accept limit. Deterministic and content-shaped, so `ProviderPayloadTooLargeError`
      (reported, the original never modified — issue #336, decision 1), not a retry.

    A *generic* malformed-request 400/422 is deliberately **not** in the taxonomy: it is almost always
    a fixable harness/config defect (a bad ``model_params.json`` key, a serialization bug), not a
    permanent property of the peer's content — so it stays a plain `ProviderAPIError` and **propagates**
    (CLAUDE.md → Provider Capabilities: "a bad model_params.json key propagates on the first raise").
    Reporting it and marking the item handled would lose the peer's message the moment the config is
    fixed; propagating leaves the message re-drivable. See issue #336's completion notes.
    """
    status = exc.status_code
    body = _body_text(exc)
    message = getattr(exc, "message", None) or str(exc)
    if status == 400 and _error_code(body, "code") in _AUDIO_REFUSALS:
        # Before the overflow test, which reads prose: "The audio input is too long" is about a
        # recording, and the structured code says so (issue #1122).
        return ProviderAudioRefusedError(message, status_code=status, body=body)
    if status in (400, 413) and is_context_overflow(f"{message} {body}"):
        # The wall (issue #276): the transcript outgrew the model's context window. Deterministic —
        # every later wake would rebuild the same over-long request and fail identically — so it is
        # classed apart from every other 400 and the session compacts and retries the turn once.
        return ProviderContextLengthError(message, status_code=status, body=body)
    if _error_code(body) == "insufficient_quota":
        # Out of funds — the account-blocked class. The **structured** code is authoritative and
        # status-independent, so a 401/403/429 all resolve to billing here rather than being
        # swallowed as auth/rate-limit below (issue #336). No false-positive risk: this is the
        # vendor's own machine-readable code, not a message-text guess.
        return ProviderBillingError(message, status_code=status, body=body)
    if status == 402:
        # Payment Required is the billing class by definition, whatever the body says: an
        # OpenAI-compatible vendor under the generic profile may refuse an empty balance with a
        # bare 402 and no `insufficient_quota` code. Classed by nature, as on every adapter
        # (issue #796).
        return ProviderBillingError(message, status_code=status, body=body)
    if status in (401, 403):
        return ProviderAuthError(
            f"Provider rejected the API key (HTTP {status}).", status_code=status, body=body
        )
    if status == 429:
        # A 429 without the structured quota code: a genuine rate limit (transient), unless the body
        # text names an out-of-funds cause — the defensive fallback for an endpoint whose body shape
        # is not confirmed (xAI-via-``openai``). The text match is scoped to the 429 body so it can
        # never re-read a 4xx that isn't rate-limit-shaped as an outage.
        if is_out_of_funds(f"{message} {body}"):
            return ProviderBillingError(message, status_code=status, body=body)
        return ProviderRateLimitError(
            "Provider rate-limited the request (HTTP 429).",
            status_code=status,
            body=body,
            retry_after=_retry_after(exc),
        )
    if status == 413:
        # A 413 that is not a context overflow (checked above): the request body was simply too
        # large. Deterministic and file-shaped — reported, never retried, never modified (issue #336).
        return ProviderPayloadTooLargeError(message, status_code=status, body=body)
    if status == 504:
        # A deadline ran out — the endpoint's or a gateway's own, never the budget the harness
        # fitted — so it is a timeout on every vendor (issue #759): retried once with more time,
        # never re-sent into the same wall three times the way a plain 5xx is (issue #589).
        return ProviderTimeoutError(
            f"The provider's deadline ran out (HTTP 504): {message}",
            status_code=status,
            body=body,
            vendor_deadline=True,
        )
    if status >= 500:
        # The provider fell over on its own side — transient, so the engine re-requests it
        # (issue #284). The SDK also retries 5xx internally; this class is what makes the policy
        # *uniform* across adapters instead of a property of whichever SDK an agent happens to run.
        return ProviderServerError(
            f"Provider failed on its own side (HTTP {status}).", status_code=status, body=body
        )
    # Carry the provider's own message so the image/audio tools can relay the true cause — and so a
    # generic malformed-request 400/422 propagates (see the docstring) rather than being reported.
    return ProviderAPIError(message, status_code=status, body=body)


def _error_code(body: str, *fields: str) -> str | None:
    """The ``error.type`` (or ``error.code``) from an OpenAI-shaped error body, if present.

    `fields` names the fields to read instead, in order. A refused recording is told apart by its
    ``code`` alone: its ``type`` is every bad request's ``invalid_request_error`` (issue #1122).

    OpenAI's out-of-funds 429 carries ``{"error": {"type": "insufficient_quota", ...}}`` — a
    structured signal, read here so the billing class does not rest on a message-text match. Any
    non-JSON or unshaped body yields ``None`` and the caller falls back to the text heuristic.
    """
    if not body:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return None
    code = next((error[f] for f in fields or ("type", "code") if error.get(f)), None)
    return code if isinstance(code, str) else None


def _body_text(exc) -> str:
    """The raw error body text from an SDK status error, for `ProviderAPIError.body`.

    The image/audio error relay (`provider_error_message`) parses this for the real cause, so
    it must be the response *text* (the JSON envelope), preferring the live response over the
    SDK's pre-parsed ``body``.
    """
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            return response.text
        except Exception:  # noqa: BLE001, S110 - unreadable body degrades to empty, never crashes
            pass
    body = getattr(exc, "body", None)
    return str(body) if body is not None else ""


def _retry_after(exc) -> float | None:
    """The ``Retry-After`` seconds hinted on a 429 response, if present and numeric."""
    response = getattr(exc, "response", None)
    if response is None:
        return None
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None
