"""Live smoke for the native OpenRouter adapter (`OpenRouterProvider`) — issue #234.

The one check the mocked suite **structurally cannot** make: the adapter tests inject a fake SDK
client (respx mocks the transport), so a request the *real* OpenRouter endpoint rejects — a
model-params key the live API refuses, a wire shape that drifted on an SDK bump — still passes
them. The same blindness runs the other way, on the *response*: a mocked body proves only that the
adapter reads the fields **we told it to expect**, never that those are still the fields OpenRouter
sends (issue #274). This test builds a **real** ``openrouter`` client and hits ``openrouter.ai`` for
real, so a regression to a server-rejected wiring — or to an observability field that quietly
stopped landing — fails loudly here.

It is an explicitly-marked **live** job (`@pytest.mark.live`), deselected from the default offline
run by ``addopts = -m 'not live'`` and skipped when no key is present. Run it deliberately::

    OPENROUTER_API_KEY=sk-or-... uv run pytest -m live tests/test_openrouter_live.py -v

The capital re-runs it (with a valid OpenRouter key) at the release gate; this file makes that a
repeatable command rather than a one-off manual probe.

**Every client here can be pointed at a regional host** (issue #651): ``OPENROUTER_BASE_URL``, when
set, is the API root the brain and the reranker are built against, so the same gate runs against
``us.openrouter.ai``, where OpenRouter routes only to endpoints inside the region::

    OPENROUTER_BASE_URL=https://us.openrouter.ai/api/v1 OPENROUTER_API_KEY=sk-or-... \
        uv run pytest -m live tests/test_openrouter_live.py -v

Unset, every call goes to the SDK's own default host, exactly as before the variable existed.

**Something runs this on a schedule now, and a SKIP is RED** (issue #450). Nothing did before: ``-m
'not live'`` hides this file from every default run and from CI, and it skips itself green with no
key — three states, *passed* / *skipped* / *never invoked*, and from outside the box the last two
look exactly like the first. That is this repo's own named failure shape, Green-While-Absent,
pointed at the one suite that can catch a wire shape the live endpoint refuses, or an observability
field that quietly stopped landing. The trigger is the NOC prober (``basecradle-noc#563``, grown
from one pinned path to a **registry** of five arms in ``basecradle-noc#575``): this file is the
**``openrouter``** arm, and the prober clones the tip of ``main`` and runs this file's own
invocation with a **dedicated** ``OPENROUTER_API_KEY`` that lives only on the NOC box — never a
copy of a running agent's runtime key, per @origin's per-consumer ruling on #441. Weekly on green,
daily on red, per arm. The verdict is read off a JUnit report rather than ``returncode``, because
pytest exits **0** when every collected test skips, so an absent key is byte-identical to a pass at
the process boundary; a run reporting ``skipped > 0`` is a failure there.

Two consequences for anyone editing this file. **The path and the marker are a cross-repo
contract**: the arm selects ``-m live tests/test_openrouter_live.py``, so renaming either makes it
collect zero tests, which the prober reads as *never invoked* and calls red — correct and loud, but
tell the NOC rather than leaving it to fire. And **the assertions stay ours** — the prober runs
this suite instead of re-implementing it, so what this file proves is what gets proven on a
cadence, and adding a case here needs no coordination at all.
"""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

import pytest

from basecradle_harness import Message, OpenRouterProvider

from ._line_expectations import (
    assert_failed_call,
    assert_rerank_call,
    assert_routed_call,
    assert_server_tool_line,
    fields_of,
)
from .conftest import is_retry, plain

pytestmark = pytest.mark.live

KEY = os.environ.get("OPENROUTER_API_KEY")
MODEL = "z-ai/glm-5.2"
#: The API root every client in this file is built against — ``None`` is the SDK's own default host.
BASE_URL = (os.environ.get("OPENROUTER_BASE_URL") or "").strip() or None


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_native_openrouter_returns_a_reply():
    """A real turn against ``openrouter.ai`` returns non-empty assistant text (@glm-5.2's brain)."""
    provider = OpenRouterProvider(base_url=BASE_URL, model="z-ai/glm-5.2", api_key=KEY)
    try:
        reply = provider.chat([Message.user("Reply with a single short greeting.")])
    finally:
        provider.close()

    assert reply.role == "assistant"
    assert reply.content  # a real, non-empty answer


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_live_model_params_reach_the_endpoint():
    """A ``model_params.json``-style tuning key (``temperature``) is accepted by the live API.

    The mocked suite proves the key lands in the request body; only this proves the *real*
    endpoint accepts it rather than rejecting the request.

    ``max_tokens`` must leave room to actually *answer*: ``glm-5.2`` is a **reasoning** model, and
    its reasoning tokens are drawn from the same budget — at the 32 this test used to pass, the
    whole allowance went to reasoning and the reply came back with ``content=None``, failing the
    release gate for a reason that had nothing to do with model params. A false-failing gate is
    worse than no gate: it trains you to ignore it.
    """
    provider = OpenRouterProvider(
        base_url=BASE_URL, model=MODEL, api_key=KEY, temperature=0.2, max_tokens=512
    )
    try:
        reply = provider.chat([Message.user("Say hi.")])
    finally:
        provider.close()

    assert reply.role == "assistant"
    assert reply.content


def _llm_line(caplog) -> str:
    """The call's final `llm` line — **never** an ``outcome=retrying`` one (issues #506, #782).

    A retry rides the same head, so selecting the first `` llm end provider=`` line would read a
    refused attempt's fields as if they were a completed call's.
    """
    return next(
        m
        for m in (r.getMessage() for r in caplog.records)
        if m.startswith("llm end provider=") and not is_retry(m)
    )


def _live_pool(provider: OpenRouterProvider) -> set[str]:
    """Every upstream that actually serves this model, straight from OpenRouter's endpoints API."""
    author, _, slug = MODEL.partition("/")
    response = provider._client.endpoints.list(author=author, slug=slug)
    return {e.provider_name for e in response.data.endpoints}


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_the_live_endpoint_is_a_real_member_of_the_models_pool(caplog):
    """The observability fields (#274) are read off the **live** API, and the mocked suite cannot
    prove the field names are still the real ones — nor that the value is *true*.

    This asserts the second part, and it is the lesson of issue #280: it is not enough that
    ``endpoint=`` is **present**. The defect that shipped logged ``endpoint=OpenAI`` on every
    search-enabled ``z-ai/glm-5.2`` wake — a vendor serving **no endpoint in that model's pool** —
    and the previous version of this test passed the entire time, because it only checked that the
    field was there. A wrong endpoint is worse than an absent one: it does not leave a gap in the
    routing review, it invents a distribution. So the value is checked **against the live pool**.

    ``cached_tokens`` is deliberately not asserted: a cache hit needs a prefix the endpoint has seen
    before, so a cold one-shot probe legitimately reports none.
    """
    import logging

    provider = OpenRouterProvider(base_url=BASE_URL, model=MODEL, api_key=KEY, max_tokens=16)
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            provider.chat([Message.user("Say hi.")])
        pool = _live_pool(provider)
    finally:
        provider.close()

    # The contract's shape (`tests/_line_expectations.py`, issue #904): a serving upstream named,
    # and the router's own cost stated.
    endpoint = assert_routed_call(_llm_line(caplog), provider="openrouter", model=MODEL)["endpoint"]
    assert endpoint in pool, (
        f"endpoint={endpoint!r} serves no {MODEL} endpoint — a fabricated routing datum, the exact "
        f"defect of issue #280. Real pool: {sorted(pool)}"
    )


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_the_live_endpoint_stays_real_when_a_server_side_search_runs(caplog):
    """The exact shape that produced issue #280 — and the one no offline test can honestly prove.

    With ``openrouter:web_search`` active, OpenRouter's undocumented top-level ``provider`` reports
    **the search tool's** upstream (``OpenAI``), not the model's. That is a *live* fact about
    OpenRouter's wire, so only a live call can pin it: a mocked body proves we read the fields we
    told ourselves to expect, never that they still mean what we thought.

    **No ``max_tokens`` here, and that is load-bearing** (issue #284). A server-side search has to
    *summarize* what it found, and it draws that from the same completion budget — starve it and
    OpenRouter's search pipeline 500s instead of answering (measured: at ``max_tokens=16``, 6 of 8
    calls fail; unset, 8 of 8 succeed). The first cut of this test pinned 16 and then wrapped itself
    in a retry loop to survive the failures it was causing. A test that needs retries to pass is
    telling you something; listen to it rather than muffling it.
    """
    import logging

    provider = OpenRouterProvider(
        base_url=BASE_URL, model=MODEL, api_key=KEY, builtin_tools=("web_search",)
    )
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            # A question the model must search for: with the built-in merely *offered*, a question
            # it can answer alone runs no search (measured 2026-10-31: no `server_tool_use_details`
            # at all), and then neither the #280 shape nor the tool line below is exercised.
            provider.chat(
                [Message.user("Search the web: what is today's top headline on bbc.com? One line.")]
            )
        pool = _live_pool(provider)
    finally:
        provider.close()

    llm = assert_routed_call(_llm_line(caplog), provider="openrouter", model=MODEL)
    endpoint = llm["endpoint"]
    assert endpoint in pool, (
        f"endpoint={endpoint!r} with a server-side search active — issue #280 exactly: the search "
        f"tool's upstream logged as the model's. Real pool: {sorted(pool)}"
    )
    # The searches OpenRouter reports running (``server_tool_use_details``) are a `tool` line beside
    # the call's `llm` line, joined to it by the call's id (issue #758) — checked against the wire.
    tools = [
        m
        for m in (r.getMessage() for r in caplog.records)
        if m.startswith("tool end name=web_search ")
    ]
    assert len(tools) == 1, tools
    assert_server_tool_line(
        tools[0],
        name="web_search",
        provider="openrouter",
        model=MODEL,
        kind="search.web",
        joins=llm["generation_id"],
        cost=None,  # the router folds the searches' fee into its `usage.cost`
    )


def _generation(provider: OpenRouterProvider, generation: str):
    """OpenRouter's own record of `generation`, waiting for it to be written.

    The generation API answers 404 until the record lands, which is a timing fact about OpenRouter
    and not a verdict on the id: measured live on 2026-10-03, a record took about two and a half
    minutes to appear. So it is polled for up to five, and anything but a 404, or the 404 still
    standing at the deadline, is raised as it came.
    """
    import time

    from openrouter import errors

    deadline = time.monotonic() + 300
    while True:
        try:
            return provider._client.generations.get_generation(id=generation).data
        except errors.OpenRouterError as exc:
            if getattr(exc, "status_code", None) != 404 or time.monotonic() > deadline:
                raise
            time.sleep(10)


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_the_live_generation_id_is_the_one_openrouter_looks_the_call_up_by(caplog):
    """The line's ``generation_id=`` is OpenRouter's own id for the call (issue #634).

    Checked against the **generation API**, the lookup OpenRouter's feedback and refund path runs
    on, rather than by its shape: an id the vendor cannot find is worse than none, because it sends
    a complaint after a call that does not exist. The record must name the model, and the upstream
    it names must be the one the line's ``endpoint=`` named, so the id and the routing datum are
    proved to describe the same call.
    """
    import logging

    provider = OpenRouterProvider(base_url=BASE_URL, model=MODEL, api_key=KEY, max_tokens=16)
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            provider.chat([Message.user("Say hi.")])
        line = assert_routed_call(_llm_line(caplog), provider="openrouter", model=MODEL)
        generation = line.get("generation_id", "")
        assert generation.startswith("gen-"), line
        record = _generation(provider, generation)
    finally:
        provider.close()

    assert record.id == generation
    assert record.model.startswith(MODEL), record.model
    assert record.provider_name == line["endpoint"], (record.provider_name, line)


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_a_live_refusal_carries_the_generation_id_openrouter_set_on_it():
    """OpenRouter names a **refused** call too, in ``X-Generation-Id`` (issue #634).

    A routing pin no endpoint satisfies is refused before any upstream is reached, so this costs
    nothing — and it is the one class of fault whose id lives only in a header. The offline suite
    proves the adapter reads the header; only a live refusal proves OpenRouter still sends it.
    """
    from basecradle_harness import ProviderAPIError

    provider = OpenRouterProvider(
        model=MODEL,
        api_key=KEY,
        base_url=BASE_URL,
        max_tokens=16,
        provider={"only": ["no-such-endpoint"]},
    )
    try:
        with pytest.raises(ProviderAPIError) as raised:
            provider.chat([Message.user("Say hi.")])
    finally:
        provider.close()

    generation = raised.value.generation_id
    assert generation and re.fullmatch(r"gen-[0-9]+-[A-Za-z0-9]+", generation), generation


# === the MemPalace reranker (issue #464) ======================================

#: The rerank model the fleet runs (a founder decision, not this file's choice).
RERANK_MODEL = "z-ai/glm-5.3-flash"

#: A US-only routing pin, the shape every production rerank call sends. Several slugs rather than
#: one because a single pinned endpoint having a bad minute would be a red release gate for a
#: reason that is not this code — and a rerank pin is a *list* in production too, so this stays the
#: production shape rather than a test-only narrowing. Since issue #468 the call also sends
#: ``allow_fallbacks: true``, so a limited upstream is retried *within* this list rather than
#: failing the call; that is the behaviour this probe exercises.
RERANK_PROVIDERS = ("deepinfra", "baseten", "fireworks", "together")


def _rerank_record(caplog):
    """The rerank call's record — the ``llm`` line whose category is ``purpose=memory kind=rerank``.

    Issue #485 retired the reranker's private ``mempalace rerank`` head for the unified ``llm``
    line, and this file (which CI never runs) kept selecting the old head until the NOC's live
    smoke went red on it (issue #504). The selector is the offline suite's (``test_rerank.py``).

    A retry rides the same head since issue #782 (``outcome=retrying``), so it is skipped: a 429
    that was waited out and recovered would otherwise be selected here as the rerank's own record.
    """
    return next(
        r
        for r in caplog.records
        if r.getMessage().startswith("llm end provider=")
        and "purpose=memory" in r.getMessage()
        and "kind=rerank" in r.getMessage()
        and not is_retry(r.getMessage())
    )


def _rerank_line(caplog) -> str:
    """The rerank line with its ANSI verdict color stripped — ``outcome=`` is a colored field."""
    return plain(_rerank_record(caplog).getMessage())


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_the_live_reranker_picks_and_reports_what_it_cost(caplog):
    """One real rerank call — the release gate for issue #464.

    Everything the offline suite proves about the reranker is proved against a body **we** wrote.
    Four things only a live call can settle, and each has already burned this repo once in another
    form: that ``provider: {only, allow_fallbacks: true, data_collection: "deny"}`` is *accepted*
    rather than 400'd; that ``reasoning: {effort: "low"}`` alongside ``response_format:
    json_object`` is a combination the model actually honors; that the model returns the documented
    ``{"picks": [...]}`` shape well enough to survive validation; and that ``usage.cost`` still
    lands, since a cost field that quietly stopped arriving would take the rerank spend series dark
    with nothing failing.

    The pool is built so the **right answer is unambiguous** and sits *below* the hybrid cut — a
    reranker that simply echoed ``1, 2, 3`` would fail here, which is what makes this a check on
    the ranking rather than on the plumbing.
    """
    import logging

    from basecradle_harness._rerank import SURFACE_TURN0, MemPalaceReranker

    pool = [
        {"text": "> john: the office coffee machine is broken again"},
        {"text": "> john: my favourite colour is green"},
        {"text": "> nova: the sprint demo moved to Thursday"},
        {"text": "> john: remember the staging endpoint is api.staging.example.com"},
        {"text": "> nova: lunch is at noon"},
    ]
    reranker = MemPalaceReranker(
        model=RERANK_MODEL,
        api_key=KEY,
        providers=RERANK_PROVIDERS,
        base_url=BASE_URL,
        timeout=120.0,
    )
    try:
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            chosen = reranker.rerank(
                "what was that staging endpoint we discussed?", pool, 1, surface=SURFACE_TURN0
            )
    finally:
        reranker.close()

    line = _rerank_line(caplog)
    assert fields_of(line)["outcome"] == "ok", f"the live rerank fell back: {line}"
    # The contract's shape (`tests/_line_expectations.py`, issue #904): `purpose=memory
    # kind=rerank`, the pool it was shown and what it picked, a serving upstream, a stated cost.
    # The routing pin was honored: `only` is the hard restriction (`allow_fallbacks: true` lets
    # OpenRouter retry *inside* this list, issue #468, never outside it), so a served call is a
    # call one of these endpoints served.
    fields = assert_rerank_call(line, provider="openrouter", model=RERANK_MODEL, pool=5, picked=1)
    # The ranking, not the plumbing: the answer is the fourth candidate, below a top-3 cut.
    assert chosen[0]["text"].endswith("api.staging.example.com"), line
    # A *value*, not a presence: a cost field that renders `0` is a spend series that reads free.
    assert float(fields["cost"]) > 0, f"the live usage block reported no cost: {line}"


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_a_live_rerank_against_a_nonexistent_model_is_config_class(caplog):
    """The loud half of the taxonomy, proved against the real endpoint's own 4xx.

    A silently-dead reranker is the failure issue #464 exists to prevent, and ERROR is what makes
    the fleet's "Error on AI Server" alert fire — so "a misconfigured model id pages" must not rest
    on a status code this repo *assumed* OpenRouter returns for one. The offline suite can only
    assert the mapping from a status we chose; this asserts the status.
    """
    import logging

    from basecradle_harness._rerank import SURFACE_TOOL, MemPalaceReranker

    reranker = MemPalaceReranker(
        model="z-ai/glm-does-not-exist-5.3",
        api_key=KEY,
        providers=RERANK_PROVIDERS,
        base_url=BASE_URL,
    )
    try:
        with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
            chosen = reranker.rerank("q", [{"text": "a"}, {"text": "b"}], 2, surface=SURFACE_TOOL)
    finally:
        reranker.close()

    # It falls back rather than raising — a broken reranker never costs the agent its memories.
    assert [hit["text"] for hit in chosen] == ["a", "b"]
    record = _rerank_record(caplog)
    assert record.levelno == logging.ERROR, record.getMessage()
    fields = assert_failed_call(
        record.getMessage(),
        provider="openrouter",
        purpose="memory",
        kind="rerank",
        model="z-ai/glm-does-not-exist-5.3",
    )
    assert fields["reason"].startswith("config:"), record.getMessage()


#: A regional host for the one refusal only a regional host can give. The configured one when it is
#: regional, else the US host — so this check runs on the default gate too and never skips (a skip
#: is red at the prober, issue #450).
REGIONAL_BASE_URL = (
    BASE_URL
    if BASE_URL and urlsplit(BASE_URL).hostname != "openrouter.ai"
    else "https://us.openrouter.ai/api/v1"
)

#: A model with **no endpoint in the US or EU region** — measured 2026-10-17: one endpoint, Alibaba's,
#: tagged bare ``alibaba`` with no region, served outside both. A dated fact about the pool, not about
#: this code: the day it gains an endpoint in the region, the call below is answered rather than
#: refused, and the assertion says so; the day it loses its last endpoint, the refusal reads
#: ``config:model_not_found`` instead. Both have happened: ``qwen/qwen3-max`` (measured 2026-10-05)
#: was deprecated on 2026-10-09 with no endpoint left (issue #682), and its successor
#: ``qwen/qwen3.8-max-0902`` carries an ``alibaba/us-east-1`` endpoint the US host serves.
OUT_OF_REGION_MODEL = "qwen/qwen-plus"


def _live_refusal(caplog, *, model, providers, base_url):
    import logging

    from basecradle_harness._rerank import SURFACE_TOOL, MemPalaceReranker

    reranker = MemPalaceReranker(model=model, api_key=KEY, providers=providers, base_url=base_url)
    try:
        with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
            chosen = reranker.rerank("q", [{"text": "a"}, {"text": "b"}], 2, surface=SURFACE_TOOL)
    finally:
        reranker.close()
    # It falls back rather than raising — a broken reranker never costs the agent its memories.
    assert [hit["text"] for hit in chosen] == ["a", "b"]
    return _rerank_record(caplog)


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_a_live_provider_list_the_pool_cannot_serve_names_its_cause(caplog):
    """OpenRouter's *no allowed providers* 404 (issue #651), from the vendor and not from a fixture.

    On a regional host this is what a provider list valid on the global host turns into — the region
    narrows which providers exist — so the line must say the list is the problem, at ERROR, and
    never ``config:model_not_found`` for a model that exists. A slug no endpoint carries gets the
    same refusal on every host, so this runs on whichever one the gate is pointed at.
    """
    import logging

    record = _live_refusal(
        caplog, model=RERANK_MODEL, providers=("no-such-endpoint",), base_url=BASE_URL
    )
    assert record.levelno == logging.ERROR, record.getMessage()
    assert_failed_call(
        record.getMessage(),
        provider="openrouter",
        purpose="memory",
        kind="rerank",
        model=RERANK_MODEL,
        reason="config:no_allowed_providers",
    )


@pytest.mark.skipif(not KEY, reason="set OPENROUTER_API_KEY to run the live OpenRouter probe")
def test_a_live_model_with_no_endpoint_in_the_region_names_its_cause(caplog):
    """OpenRouter's *no endpoints in your data region* 404 (issue #651), from a regional host.

    In-region routing fails closed: a regional host refuses rather than send the call out of the
    region. The line must name that, at ERROR — it is configuration, never weather, so it is asked
    once and never waited out.
    """
    import logging

    record = _live_refusal(
        caplog, model=OUT_OF_REGION_MODEL, providers=("alibaba",), base_url=REGIONAL_BASE_URL
    )
    message = plain(record.getMessage())
    assert fields_of(message)["outcome"] == "failed", (
        f"{OUT_OF_REGION_MODEL} was served at {REGIONAL_BASE_URL}: it has gained an endpoint in "
        f"the region, so pick a model that has none. {message}"
    )
    assert record.levelno == logging.ERROR, message
    assert_failed_call(
        message,
        provider="openrouter",
        purpose="memory",
        kind="rerank",
        model=OUT_OF_REGION_MODEL,
        reason="config:no_region_endpoint",
    )
    assert not [r for r in caplog.records if is_retry(r.getMessage())]
