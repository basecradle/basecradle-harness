"""Recognize the *nature* of a provider failure from its error text — the taxonomy's heuristics.

The three-way provider-failure taxonomy (issue #336) classifies every fault by its nature, never by
the vendor: transient (retried), permanent-for-the-request (reported once, never retried), and
account-blocked / out-of-funds (reported, debounced, self-healing). Most of the wire signals an
adapter maps are **structured** — an HTTP status, an ``error.type`` code — and those are read
directly where they live. Some signals are not, and this module holds their heuristics:

- `is_out_of_funds` — the billing / insufficient-credit class, for the one adapter whose out-of-funds
  shape is *not* a clean status code: the native xAI gRPC path overloads ``RESOURCE_EXHAUSTED`` for
  rate limits, client-side message-too-large, *and* (plausibly) credit exhaustion, so it must be
  disambiguated on the detail string. xAI's exact out-of-credit gRPC shape could not be confirmed
  from its published docs, so this is matched **defensively** (issue #336 says to, and to say so).
- `is_too_large` — the payload-too-large class, for the same xAI gRPC path, where the ``xai-sdk``'s
  own 20 MiB channel cap raises a *client-side* ``RESOURCE_EXHAUSTED`` reading ``Sent message larger
  than max`` before anything reaches the wire (the 2026-07-21 @briggs incident).
- `refused_tool_schema` — the *one tool's schema was refused* class (issue #496), where the useful
  content of the error is not merely its nature but **which tool**: xAI states an
  ``INVALID_ARGUMENT`` naming the offending tool, and that name is what lets the adapter drop one
  tool instead of losing the wake.
- `routing_refusal` — OpenRouter's two *I could not route this* refusals (issue #651), both HTTP
  404 and both configuration: no endpoint for the model in a regional host's region, or endpoints
  in it that the configured provider list permits none of. The status alone cannot tell them from
  each other or from a missing model, and the reason a fallback line carries must name which.
- `folded_http_status` — the HTTP status an endpoint answered a **gRPC** call with (issue #962).
  gRPC has no code for "the server answered HTTP 525", so its core library folds a non-200 HTTP/2
  ``:status`` into a gRPC code (``400`` → ``INTERNAL``, ``401`` → ``UNAUTHENTICATED``, ``403`` →
  ``PERMISSION_DENIED``, ``404`` → ``UNIMPLEMENTED``, ``429``/``502``/``503``/``504`` →
  ``UNAVAILABLE``, every other status, Cloudflare's ``520``–``527`` among them, → ``UNKNOWN``) and
  keeps the number only in the detail: ``Received http2 header with status: 525``. The code alone
  cannot say what the endpoint said, so the number in the text decides.

Each is a sibling of `basecradle_harness._context.is_context_overflow` — a phrase match on a
provider error string — and each **fails safe** exactly as it does: a phrasing they do not recognize
is simply not recognized, and the adapter falls through to its existing classification (a bare
``RESOURCE_EXHAUSTED`` stays a rate limit). A false negative costs one misclassified fault; the
patterns are kept narrow so a false positive — reporting a rate limit as an out-of-funds outage — is
the rarer mistake.
"""

from __future__ import annotations

import re

#: Phrases that mean *the account cannot pay for this request* — out of credit / quota / funds.
#: Anchored on the money words a billing rejection uses, kept clear of the ones a *rate* limit uses
#: ("rate", "per minute", "too many requests"), so a genuine 429 is never read as an outage. "quota"
#: is included because OpenAI's own out-of-funds body says ``insufficient_quota`` — but the adapter
#: reads that structured code first and only falls back to this text match for a vendor (xAI) that
#: gives no code. Matches OpenAI's human message ("exceeded your current quota, please check your
#: plan and billing details") and the plain shapes an xAI/OpenRouter body is likely to use. Vertex AI
#: (issue #655) refuses a project whose billing is off with a 403 that the Google adapter reads by its
#: structured ``BILLING_DISABLED`` reason first; the text alternatives below are its two wordings —
#: *"The billing account for the owning project is disabled …"* and *"This API method requires
#: billing to be enabled"*. Anthropic (issue #725) states its own two account-blocked shapes in prose
#: too: *"Your credit balance is too low …"* (the ``credit balance`` alternative) and a spend limit
#: the account set itself, *"You have reached your specified API usage limits. You will regain access
#: on …"* — which heals only with a human raising the limit or the period rolling over, the billing
#: class's own shape rather than a rate limit's.
_OUT_OF_FUNDS_PHRASES = re.compile(
    r"insufficient[ _-]?(?:quota|funds|credit|balance)"
    r"|out of (?:credit|credits|funds|quota)"
    r"|no (?:remaining )?(?:credit|credits|funds|balance)"
    r"|(?:add|top[ -]?up|purchase|buy) (?:more )?credit"
    r"|(?:credit|prepaid) balance"
    r"|payment required"
    r"|billing (?:details|hard limit|issue)"
    r"|check your plan and billing"
    r"|exceeded your current quota"
    r"|billing[ _](?:account (?:for the owning project )?is )?disabled"
    r"|requires billing to be enabled"
    r"|reached your specified (?:api )?usage limits?",
    re.IGNORECASE,
)

#: Phrases that mean *the request body was too large to send* — the payload-too-large class. Written
#: for the client-side gRPC shape the ``xai-sdk`` raises (``Sent message larger than max (X vs. Y)``),
#: plus the plain HTTP wordings a 413-shaped body uses. Kept off "context"/"token" wordings, which are
#: `is_context_overflow`'s job and route to the self-healing compaction path instead.
_TOO_LARGE_PHRASES = re.compile(
    r"sent message larger than max"
    r"|message larger than max"
    r"|(?:request|payload|body|message|file|image) (?:entity )?too large"
    r"|exceeds the maximum (?:allowed )?(?:request |payload |upload )?size"
    r"|payload size exceeds",
    re.IGNORECASE,
)


#: *"I will not accept this tool's schema"* — and **xAI states it in two different shapes**, which is
#: the whole reason this constant has a story (issue #496). The report that opened the issue quoted::
#:
#:     Failed to start sampling: [invalid_client_tool_schema] workmail__send_email: tool parameter
#:     root must be an object type (root schema is an anyOf/oneOf union with a non-object branch)
#:
#: and the live endpoint, asked the same question with the same schema on the same day, answered::
#:
#:     workmail__send_email: tool parameter root must be an object type (root schema is an
#:     anyOf/oneOf union with a non-object branch)
#:
#: — no ``Failed to start sampling:``, and **no bracketed code at all**. The first draft anchored on
#: that code alone, on the reasoning that a machine-readable identifier is the part a vendor is least
#: likely to reword. Sound reasoning, false premise: it does not always send one. Against the live
#: text the matcher would have returned ``None`` on every refusal, the reactive drop would never have
#: fired, and the mechanism built to keep one tool from costing a wake would have been **dead while
#: reporting nothing** — this repo's own silently-dead-reranker shape, inside the fix for it. The
#: live gate caught it, which is why that gate exists.
#:
#: So both shapes are matched, and the safety comes from a **two-part** test rather than from one
#: literal: the text must carry a tool-schema *signal*, and the tool name must sit where the vendor
#: puts it — right after the bracketed code, or at the very start of the detail. The name is matched
#: against the character class a tool name can actually contain (providers require ``[A-Za-z0-9_-]``;
#: `_mcp._sanitize` already coerces MCP names into it). The caller then checks the name against the
#: tools it *actually offered*, so a false positive costs nothing.
_TOOL_SCHEMA_SIGNAL = re.compile(
    r"invalid_client_tool_schema|tool parameter|tool schema", re.IGNORECASE
)
_REFUSED_BY_CODE = re.compile(
    r"\[invalid_client_tool_schema\]\s*(?P<name>[A-Za-z0-9_-]{1,64})\s*:\s*(?P<reason>\S.*)",
    re.IGNORECASE | re.DOTALL,
)
_REFUSED_BY_LEAD = re.compile(
    r"\A(?P<name>[A-Za-z0-9_-]{1,64})\s*:\s*(?P<reason>\S.*)",
    re.DOTALL,
)


def refused_tool_schema(text: str) -> tuple[str, str] | None:
    """Did the provider refuse one named tool's schema, and which one (issue #496)?

    Returns ``(tool_name, reason)`` in the vendor's own words, or ``None`` when this error is not
    that. Fails safe like its siblings: an unrecognized phrasing returns ``None`` and the adapter
    keeps its existing classification, so the worst case is the behavior that existed before the
    per-tool drop — the fault propagates and the wake fails visibly.
    """
    if not text:
        return None
    found = _REFUSED_BY_CODE.search(text)
    if found is None:
        # No bracketed code: accept the bare ``NAME: reason`` form, but only when the text also says
        # it is about a tool's schema. Without that second half a generic ``model: not found`` would
        # read as a tool refusal and change a plain `ProviderError`'s class for nothing.
        if not _TOOL_SCHEMA_SIGNAL.search(text):
            return None
        found = _REFUSED_BY_LEAD.match(text)
    if found is None:
        return None
    return found.group("name"), found.group("reason").strip()


#: OpenRouter's two routing refusals (issue #651), keyed by the ``reason`` suffix each one files
#: under, in the vendor's own words as the live endpoint sent them on 2026-10-05 — from
#: ``us.openrouter.ai`` and ``eu.openrouter.ai`` alike, and the second from the global host too:
#:
#: - ``No endpoints found supporting your data region.`` — a regional host found no endpoint for the
#:   model in its region. It **fails closed**: in-region routing never leaves the region to answer.
#: - ``No allowed providers are available for the selected model. Providers serving <model>: …, but
#:   your request's provider.only preference permits only: …`` — endpoints exist, and the
#:   configured ``only`` list names none of them. On a regional host this is the shape a provider
#:   list valid on the global host takes, because the region narrows which providers exist.
#:
#: Matched on the text because a 404 is the only status either carries, and the same status means
#: "no such model" elsewhere. Matched on the leading sentence, never the list after it, which names
#: providers and changes whenever the pool does.
_ROUTING_REFUSALS = (
    ("no_region_endpoint", "no endpoints found supporting your data region"),
    ("no_allowed_providers", "no allowed providers are available for the selected model"),
)


def routing_refusal(text: str) -> str | None:
    """Which of OpenRouter's routing refusals this error text is, or ``None`` (issue #651).

    ``no_region_endpoint`` or ``no_allowed_providers``: both are configuration — the same request
    fails the same way until someone changes the model, the provider list, or the host — so a
    caller files them config-class and never retries them. Fails safe like its siblings: a phrasing
    it does not recognize returns ``None`` and the caller keeps its existing classification.
    """
    folded = (text or "").casefold()
    return next((reason for reason, phrase in _ROUTING_REFUSALS if phrase in folded), None)


#: gRPC core's own sentence for an HTTP/2 response whose ``:status`` was not 200, the only place the
#: HTTP status survives the fold into a gRPC code (`folded_http_status`). Anchored on the library's
#: wording, never a vendor's: every client built on gRPC core writes it, whoever runs the endpoint.
_HTTP2_STATUS = re.compile(r"received http2 header with status: ?(\d{3})\b", re.IGNORECASE)


def folded_http_status(text: str) -> int | None:
    """The HTTP status gRPC core folded into a gRPC code, read back from the detail (issue #962).

    Returns the status (``525``) when the text is gRPC core's account of a non-200 HTTP/2 response,
    else ``None``. The caller names the fault by the status, exactly as an HTTP adapter would for the
    same status (`telemetry/contract.md` → Fault Slugs), because the code it arrived under is the
    library's lossy guess at it. Fails safe like its siblings: a wording it does not recognize
    returns ``None`` and the adapter keeps the classification the code gives.
    """
    found = _HTTP2_STATUS.search(text or "")
    if found is None:
        return None
    status = int(found.group(1))
    return status if 100 <= status <= 599 else None


def is_out_of_funds(text: str) -> bool:
    """Does this provider error text say the account is out of credit / quota (issue #336)?

    Fails safe: an unrecognized phrasing returns ``False`` and the adapter keeps its existing
    classification (a bare gRPC ``RESOURCE_EXHAUSTED`` stays a rate limit). See `_OUT_OF_FUNDS_PHRASES`
    for why the pattern is deliberately narrow.
    """
    return bool(text) and bool(_OUT_OF_FUNDS_PHRASES.search(text))


def is_too_large(text: str) -> bool:
    """Does this provider error text say the request body was too large to send (issue #336)?

    The client-side ``xai-sdk`` message-size overflow and the HTTP-413 wordings. Fails safe (an
    unrecognized phrasing returns ``False``), and stays clear of context/token wordings so a genuine
    context overflow still routes to compaction rather than an untouched-file report.
    """
    return bool(text) and bool(_TOO_LARGE_PHRASES.search(text))
