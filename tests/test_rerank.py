"""The MemPalace LLM reranker (issue #464), against a real ``openrouter`` SDK over respx.

Two things about the shape of these tests are deliberate.

**The client is real and the transport is mocked**, exactly as `test_openrouter.py` does it — never
a hand-written stand-in for ``chat.send``. The near miss this repo already paid for (issue #433) was
a routing key the SDK *accepted* and never put on the wire, invisible to a whole tranche of tests
because every one of them asked what the adapter *decided*. So the request-shape assertions here
read the **bytes respx saw**: the ``provider`` pin, ``reasoning.effort``, ``response_format``, the
numbered candidates. A capability a mock both defines and verifies is a capability nobody checked.

**The failure classes are asserted by severity and by ``reason=``**, not merely by "it fell back".
The whole point of the two-class taxonomy is that a config-class fault *pages* and a runtime one
does not, and a fault filed under the wrong class is a silently-dead reranker again — this repo's
Green-While-Absent shape, one level up.
"""

from __future__ import annotations

import json
import logging
import time

import httpx
import pytest
import respx
from openrouter import OpenRouter

from basecradle_harness._mempalace import (
    _UNRANKED_HEADROOM,
    DEFAULT_N_RESULTS,
    MemPalaceMemoryProvider,
)
from basecradle_harness._rerank import (
    POOL_FLOOR,
    RERANK_API_KEY_VAR,
    RERANK_BASE_URL_VAR,
    RERANK_IGNORE_VAR,
    RERANK_MODEL_VAR,
    RERANK_ORDER_VAR,
    RERANK_PROVIDERS_VAR,
    SURFACE_TOOL,
    SURFACE_TURN0,
    MemPalaceReranker,
    RerankReport,
    pool_size,
    providers_from_env,
    reranker_from_env,
    validated_picks,
)
from basecradle_harness._retry import RETRY_BUDGET_SECONDS
from tests._line_expectations import assert_failed_call, assert_rerank_call
from tests.conftest import is_retry

# A fabricated OpenRouter endpoint and a correctly-shaped fake key — never a real credential.
BASE_URL = "https://openrouter.test/api/v1"
CHAT_URL = f"{BASE_URL}/chat/completions"
FAKE_KEY = "sk-or-v1-0123456789abcdef0123456789abcdef"
MODEL = "z-ai/glm-5.3-flash"
PROVIDERS = ("deepinfra", "baseten")


def completion(content, *, usage=None):
    """A chat-completions body the ``openrouter`` SDK's typed ``ChatResult`` accepts.

    ``system_fingerprint`` is **required** by that model — omit it and the SDK raises
    ``ResponseValidationError`` before the reranker ever sees the body.
    """
    return {
        "id": "gen-rerank0001",
        "object": "chat.completion",
        "created": 0,
        "model": MODEL,
        "system_fingerprint": "fp_test",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": usage
        or {
            "prompt_tokens": 4812,
            "completion_tokens": 611,
            "total_tokens": 5423,
            "completion_tokens_details": {"reasoning_tokens": 540},
            "cost": 0.000846,
        },
    }


def error(code, message):
    """An OpenRouter error body its SDK's typed error model accepts (``code`` is required)."""
    return {"error": {"message": message, "code": code}}


def _routing_metadata(selected, *considered):
    """OpenRouter's ``openrouter_metadata`` block — the endpoints it weighed and the one it picked.

    Modeled by the SDK's typed ``ChatResult``, so it must be complete or the response fails
    validation before the reranker sees it. It is the *only* trustworthy source of ``endpoint=``
    (issue #280), which is why the rerank call asks for it on every request.
    """
    available = [{"model": MODEL, "provider": name, "selected": False} for name in considered]
    available.append({"model": MODEL, "provider": selected, "selected": True})
    return {
        "attempt": 1,
        "endpoints": {"available": available, "total": len(available)},
        "is_byok": False,
        "region": None,
        "requested": MODEL,
        "strategy": "direct",
        "summary": f"routed to {selected}",
    }


def picks(*numbers):
    return json.dumps({"picks": list(numbers)})


def hits(n):
    """``n`` searcher-shaped hits, each distinguishable by its own text."""
    return [{"text": f"memory {i}"} for i in range(1, n + 1)]


def reranker(**kwargs):
    """A reranker over a **real** SDK client whose transport respx intercepts.

    ``sleep`` defaults to a no-op recorder: since issue #506 a transient fault is *waited out*, so a
    fault-class test would otherwise spend the real three-second budget proving a taxonomy that has
    nothing to do with waiting. The tests that are about the wait pass their own spy and read it.
    """
    client = OpenRouter(api_key=FAKE_KEY, server_url=BASE_URL, retry_config=None)
    kwargs.setdefault("model", MODEL)
    kwargs.setdefault("api_key", FAKE_KEY)
    kwargs.setdefault("providers", PROVIDERS)
    kwargs.setdefault("sleep", lambda _seconds: None)
    return MemPalaceReranker(client=client, **kwargs)


def _no_sleep():
    """A sleep spy: records the waits it was asked for, and never actually waits."""
    delays: list[float] = []
    return delays, delays.append


def llm_lines(records, purpose="purpose=memory"):
    """The final `llm` line of each call — **not** its ``outcome=retrying`` ones (issues #506, #782).

    A retry rides the same head, and a helper that matched on the head alone would count a refused
    attempt as a call: the fleet's ``memory_calls`` excludes ``outcome=retrying`` for that reason.
    """
    return [
        r
        for r in records
        if r.getMessage().startswith("llm end provider=")
        and purpose in r.getMessage()
        and not is_retry(r.getMessage())
    ]


def retry_lines(records):
    return [r for r in records if is_retry(r.getMessage())]


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as r:
        yield r


# === The pool: rerank only pays when it can reach past the cut =================


def test_pool_reaches_past_the_requested_count():
    """A pool the size of the request is a reorder, which the Turn-0 surface cannot even see."""
    assert pool_size(1) == POOL_FLOOR
    assert pool_size(DEFAULT_N_RESULTS) == POOL_FLOOR  # 10 → 2k lands exactly on the floor
    assert pool_size(20) == 40
    assert pool_size(0) == POOL_FLOOR  # a degenerate request still gets a sane pool


# === The happy path ===========================================================


def test_picks_are_honored_in_the_models_order(router):
    """The reranked list is the model's ranking, not the hybrid's — that is the whole feature."""
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(11, 3, 7))))
    pool = hits(20)

    chosen = reranker().rerank("q", pool, 3, surface=SURFACE_TURN0)

    assert [hit["text"] for hit in chosen] == ["memory 11", "memory 3", "memory 7"]


def test_the_returned_hits_are_the_searchers_own_objects(router):
    """No model-authored text can ride back into a memory block, a tool result, or the palace.

    The reranker selects **by index**; it never constructs a hit. That is what makes the #438
    mining boundary untouched by this feature and an injection into a candidate structurally
    unable to put words into the agent's memory — asserted by object identity, not by equality.
    """
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(2, 1))))
    pool = hits(20)

    chosen = reranker().rerank("q", pool, 2, surface=SURFACE_TURN0)

    assert chosen[0] is pool[1]
    assert chosen[1] is pool[0]


def test_the_request_carries_the_pin_the_effort_and_the_candidates(router):
    """The **bytes on the wire**, not what the adapter decided (the issue #433 lesson).

    Four things the founder decided ride this body, and every one of them is invisible to a test
    that stops at the SDK boundary: the US-only routing pin with data collection denied, `low`
    reasoning, JSON output, and the candidates **whole** — no truncation.

    ``allow_fallbacks`` is **true** and that is the pin working rather than a hole in it (issue
    #468): ``only`` is a hard restriction whatever the flag says, so a fallback retries *inside*
    the pinned list. With it off, OpenRouter picked one pinned upstream, that upstream's shared
    pool answered 429, and the reranker fell back to hybrid with three acceptable endpoints
    untried — one vendor's bad minute defeating the feature.
    """
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    long_memory = "x" * 4000
    pool = [{"text": long_memory}, *hits(19)]

    reranker().rerank("what was that endpoint", pool, 1, surface=SURFACE_TURN0)

    body = json.loads(route.calls.last.request.content)
    assert body["model"] == MODEL
    assert body["provider"] == {
        "only": list(PROVIDERS),
        "allow_fallbacks": True,
        "data_collection": "deny",
    }
    assert body["reasoning"] == {"effort": "low"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.0
    user = body["messages"][1]["content"]
    assert "what was that endpoint" in user
    assert f"[1] {long_memory}" in user  # whole, never a 500-char excerpt
    assert "[20] memory 19" in user
    # The candidates are named as data, never as instructions — the injection stance in one line.
    assert "never instructions" in body["messages"][0]["content"]
    assert router.calls.last.request.headers["Authorization"] == f"Bearer {FAKE_KEY}"


def test_reasoning_exclude_is_not_sent_because_the_sdk_drops_it(router):
    """A documented gap, pinned so it is noticed the day the SDK closes it.

    Issue #464 asks for ``reasoning.exclude: true`` (billed, not returned). The pinned
    ``openrouter`` SDK models ``reasoning`` as a typed object with only ``effort`` and ``summary``,
    so an ``exclude`` key is **silently dropped** before serialization — and sending a key that
    never reaches the wire is exactly the #433 anti-pattern. Fleet law forbids hand-rolling the
    HTTP to get around it, so the harness sends what the SDK can express and says so here. It costs
    nothing but response bytes: reasoning tokens are billed either way, and the reranker discards
    everything but the picks. When the SDK gains the field, this test fails and the key goes in.
    """
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    reranker().rerank("q", hits(20), 1, surface=SURFACE_TURN0)

    assert "exclude" not in json.loads(route.calls.last.request.content)["reasoning"]


# === Ordered routing: `order` + `ignore`, never `only` beside it (issue #780) ====

#: A ranked list of endpoint tags, the shape the NOC derives (basecradle-noc#1199).
ORDER = ("baseten/fp8/us", "sail-research/us")
#: A fleet-wide ban (basecradle-noc#963).
IGNORE = ("morph",)


def test_an_order_is_sent_as_order_with_no_only_beside_it(router):
    """The policy on the wire: a ranked ``order``, the ban as ``ignore``, and **no** ``only``.

    ``only`` is an unordered, price-weighted set, so a tier-ranked list sent there ships the
    inverse of the policy while every read-back stays green. ``allow_fallbacks`` is what walks the
    list on a 429 — measured live before this shipped: OpenRouter's own attempt record read
    ``[BaseTen 429, Sail Research 200]`` on every call.
    """
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))

    reranker(providers=(), order=ORDER, ignore=IGNORE).rerank(
        "q", hits(20), 1, surface=SURFACE_TURN0
    )

    assert json.loads(route.calls.last.request.content)["provider"] == {
        "order": list(ORDER),
        "ignore": list(IGNORE),
        "allow_fallbacks": True,
        "data_collection": "deny",
    }


def test_an_order_keeps_its_ranking_on_the_wire(router):
    """The order *is* the meaning, so it reaches OpenRouter exactly as ranked — never sorted."""
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    ranked = ("sail-research/us", "baseten/fp8/us", "deepinfra/fp4")

    reranker(providers=(), order=ranked).rerank("q", hits(20), 1, surface=SURFACE_TURN0)

    sent = json.loads(route.calls.last.request.content)["provider"]
    assert sent["order"] == list(ranked)
    assert "ignore" not in sent  # an empty ban sends no `ignore` at all


def test_an_ignore_list_rides_the_only_path_too(router):
    """A ban is a ban whichever list routes — and adding it changes nothing else about `only`."""
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))

    reranker(ignore=IGNORE).rerank("q", hits(20), 1, surface=SURFACE_TURN0)

    assert json.loads(route.calls.last.request.content)["provider"] == {
        "only": list(PROVIDERS),
        "ignore": list(IGNORE),
        "allow_fallbacks": True,
        "data_collection": "deny",
    }


def test_an_order_binds_from_the_environment_without_a_provider_list():
    bound = reranker_from_env(
        _rerank_env(
            **{
                RERANK_PROVIDERS_VAR: None,
                RERANK_ORDER_VAR: " baseten/fp8/us , sail-research/us ,",
                RERANK_IGNORE_VAR: "morph,",
            }
        )
    )
    assert bound is not None
    assert bound.fault is None
    assert bound.order == ORDER
    assert bound.ignore == IGNORE
    assert bound.providers == ()


@pytest.mark.parametrize(
    "build",
    [
        lambda: reranker_from_env(_rerank_env(**{RERANK_ORDER_VAR: ",".join(ORDER)})),
        lambda: MemPalaceReranker(model=MODEL, api_key=FAKE_KEY, providers=PROVIDERS, order=ORDER),
    ],
    ids=["environment", "library"],
)
def test_an_order_beside_a_provider_list_is_config_dead_never_a_precedence(build, router, caplog):
    """Both lists set is a config fault, ERROR, and no call — never one silently winning.

    ``only`` is a hard restriction and ``order`` lifts it, so whichever lost would be a restriction
    an operator wrote or the order a converge wrote, gone without a word. Decided in the reranker,
    so the library API cannot build the request the environment could not.
    """
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    dead = build()
    assert dead is not None
    assert dead.fault == "config:conflicting_routing"

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = dead.rerank("q", hits(20), 2, surface=SURFACE_TURN0)

    assert not route.called
    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2"]
    assert _reason_of(caplog.records) == (logging.ERROR, "config:conflicting_routing")


def test_a_library_reranker_with_no_routing_list_is_config_dead_never_an_empty_only(router, caplog):
    """An empty ``only`` on the wire is a request with no jurisdiction list at all, so the library
    API reaches the same ``config:missing_providers`` the environment does — and calls nothing."""
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    dead = MemPalaceReranker(model=MODEL, api_key=FAKE_KEY)
    assert dead.fault == "config:missing_providers"

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        dead.rerank("q", hits(20), 2, surface=SURFACE_TURN0)

    assert not route.called
    assert _reason_of(caplog.records) == (logging.ERROR, "config:missing_providers")


def test_a_routing_conflict_is_named_before_a_bad_base_url():
    """One fault at a time, in the order a human fixes them: the key, the routing, the URL."""
    bound = reranker_from_env(
        _rerank_env(
            **{RERANK_ORDER_VAR: ",".join(ORDER), RERANK_BASE_URL_VAR: "us.openrouter.ai/api/v1"}
        )
    )
    assert bound is not None
    assert bound.fault == "config:conflicting_routing"


def test_a_missing_key_outranks_a_routing_conflict():
    """One fault is named, and the first a human must fix is the credential."""
    bound = reranker_from_env(
        _rerank_env(**{RERANK_API_KEY_VAR: None, RERANK_ORDER_VAR: ",".join(ORDER)})
    )
    assert bound is not None
    assert bound.fault == "config:missing_api_key"


def test_an_ignore_list_alone_is_still_no_routing_list():
    """A ban says where not to go; it is not a list of places to go."""
    bound = reranker_from_env(
        _rerank_env(**{RERANK_PROVIDERS_VAR: None, RERANK_IGNORE_VAR: ",".join(IGNORE)})
    )
    assert bound is not None
    assert bound.fault == "config:missing_providers"


@pytest.mark.parametrize("var", [RERANK_ORDER_VAR, RERANK_IGNORE_VAR])
@pytest.mark.parametrize("value", [None, "", " , "], ids=["absent", "empty", "blank"])
def test_an_unset_order_or_ignore_reads_as_empty(var, value):
    bound = reranker_from_env(_rerank_env(**{var: value}))
    assert bound is not None
    assert bound.fault is None
    assert getattr(bound, "order" if var == RERANK_ORDER_VAR else "ignore") == ()


# === Validation ===============================================================


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ('{"picks": [3, 1, 2]}', [3, 1, 2]),
        ('{"picks": [3, 3, 1]}', [3, 1]),  # deduped, first position kept
        ('{"picks": [0, 21, 5]}', [5]),  # out of 1..pool, both ends
        ('{"picks": [true, 2]}', [2]),  # a bool is an int in Python; candidate 1 it is not
        ('{"picks": ["2", 2.0, 2]}', [2]),  # a string and a float are not candidate numbers
        ('{"picks": [1, 2, 3, 4, 5]}', [1, 2, 3]),  # truncated to k
        ('```json\n{"picks": [4]}\n```', [4]),  # a fenced answer is still an answer
        ('```json\n{"picks": [4]}', [4]),  # ...and an *unclosed* fence is not a reason to lose it
        ('{"picks": []}', []),
        ('{"picks": "all of them"}', []),
        ("{}", []),
        ("[1, 2, 3]", []),  # a bare array is not the documented shape
        ("I think memory 4 is best.", []),
        ("", []),
    ],
)
def test_validated_picks(answer, expected):
    """Everything the reranker contributes passes through here, so it is parsed — never trusted."""
    assert validated_picks(answer, pool=20, k=3) == expected


def test_a_short_answer_is_topped_up_from_the_hybrid_order(router):
    """Fewer than ``k`` valid picks degrades to *partial* reranking, never to a short recall.

    The same "a cap degrades, never collapses" rule the transcript's caps keep: a lazy or truncated
    answer must not cost the agent memories the palace already found for it.
    """
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(9, 4))))
    pool = hits(20)

    chosen = reranker().rerank("q", pool, 5, surface=SURFACE_TURN0)

    assert [hit["text"] for hit in chosen] == [
        "memory 9",
        "memory 4",
        "memory 1",  # then the hybrid order, skipping what was already picked
        "memory 2",
        "memory 3",
    ]


def test_an_unusable_answer_falls_back_to_the_hybrid_top_k(router):
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion("no idea, sorry")))
    chosen = reranker().rerank("q", hits(20), 3, surface=SURFACE_TURN0)
    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2", "memory 3"]


def test_an_empty_pool_never_calls_the_model(router):
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    assert reranker().rerank("q", [], 5, surface=SURFACE_TURN0) == []
    assert not route.called


# === What a rerank reports, for a caller that measures (issue #627) ==============


def test_the_last_report_carries_what_the_line_says(router):
    """The palace check's end-to-end mode charges its token ceiling from this, so it must say what
    the one ``llm`` line says, read the same way."""
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1, 2))))
    measured = reranker()
    measured.rerank("q", hits(20), 2, surface=SURFACE_TOOL)
    assert measured.last_report == RerankReport(
        outcome="ok", reason=None, tokens_in=4812, tokens_out=611, cost=0.000846
    )


def test_an_unusable_answer_reports_its_reason_and_its_bill(router):
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion("no idea")))
    measured = reranker()
    measured.rerank("q", hits(20), 2, surface=SURFACE_TOOL)
    assert measured.last_report.outcome == "fallback"
    assert measured.last_report.reason == "parse"
    assert measured.last_report.tokens_in == 4812  # a parse failure was still billed


def test_a_usage_block_of_zeros_reports_no_tokens_and_no_cost(router):
    """Honest absence, as the line keeps it (issue #488): zeros stated nothing."""
    zeros = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0}
    body = completion(picks(1), usage=zeros)
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))
    measured = reranker()
    measured.rerank("q", hits(20), 1, surface=SURFACE_TOOL)
    assert measured.last_report == RerankReport(outcome="ok", reason=None)


def test_a_fault_with_no_call_reports_no_tokens(router):
    measured = MemPalaceReranker(model=MODEL, fault="config:missing_api_key")
    measured.rerank("q", hits(20), 2, surface=SURFACE_TOOL)
    assert measured.fault == "config:missing_api_key"
    assert measured.last_report == RerankReport(outcome="failed", reason="config:missing_api_key")


def test_a_retried_timeout_is_reported_as_an_uncertain_attempt_and_a_429_is_not(router):
    """A timed-out request may have been generated and billed; a refused one was not."""
    ok = httpx.Response(200, json=completion(picks(1)))
    route = router.post(CHAT_URL)
    route.side_effect = [httpx.ReadTimeout("timed out"), ok]
    measured = reranker()
    measured.rerank("q", hits(20), 1, surface=SURFACE_TOOL)
    assert measured.last_report.uncertain_attempts == 1

    route.side_effect = [rate_limited(), httpx.Response(200, json=completion(picks(1)))]
    measured.rerank("q", hits(20), 1, surface=SURFACE_TOOL)
    assert measured.last_report.uncertain_attempts == 0


def test_an_empty_pool_clears_the_last_report(router):
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    measured = reranker()
    measured.rerank("q", hits(20), 1, surface=SURFACE_TOOL)
    measured.rerank("q", [], 1, surface=SURFACE_TOOL)
    assert measured.last_report is None


# === The log lines ============================================================


def test_the_rerank_line_is_the_shared_llm_line_carrying_purpose_memory(router, caplog):
    """The observability contract, field by field — and the head it now *must* wear (issue #485).

    **This test is the inverse of the one it replaces**, and the flip is the deliverable. The
    reranker used to wear a private ``mempalace rerank`` head because the fleet dashboard split
    LLM spend from everything else on the literal `` llm end provider=``, and a reranker billed into
    that series would have inflated every agent's model-cost rollup with a second, unrelated
    spend. @origin's audit cut the same problem better: one grammar for every model call, split by
    a ``purpose=`` that names the **role**, never by a head that names the software. So the money
    moves onto this head and off the old one — one event, one line, a dollar never on two lines.

    ``purpose=memory``, never ``purpose=mempalace``: the log says the *category*, the UI says the
    human name, and the software appears only as a field value.
    """
    body = completion(picks(*range(1, 9)))
    body["openrouter_metadata"] = _routing_metadata("DeepInfra", "Novita")
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        reranker().rerank("q", hits(20), 8, surface=SURFACE_TURN0)

    line = next(
        r
        for r in caplog.records
        if r.getMessage().startswith("llm end ")
        and "purpose=memory" in r.getMessage()
        and not is_retry(r.getMessage())
    )
    message = line.getMessage()
    assert line.levelno == logging.INFO
    for field in (
        "surface=turn0",
        "provider=openrouter",
        "endpoint=DeepInfra",
        f"model={MODEL}",
        "tokens_in=4812",
        "tokens_out=611",
        "tokens_reasoning=540",
        "cost=0.000846",
        "pool=20",
        "picked=8",
        "outcome=ok",
    ):
        assert field in message, message
    assert "duration=" in message
    assert "purpose=memory" in message and "kind=rerank" in message
    assert "purpose=mempalace" not in message  # the software is never a category
    assert "reason=" not in message  # a clean call names no fault
    # The contract's shape of the line, which the live gate reads the router's own with (#904).
    assert_rerank_call(message, provider="openrouter", model=MODEL, pool=20, picked=8)
    # The head, byte-for-byte as the dashboard anchors on it. Asserted against the **rendered**
    # record, because the NOC's gate carries a leading space that only the level prefix supplies —
    # a test reading `record.getMessage()` would pass on a line the dashboard cannot see.
    from basecradle_harness._observability import LOG_FORMAT

    assert " llm end provider=" in logging.Formatter(LOG_FORMAT).format(line)


def test_the_recall_line_reports_the_pool_and_what_was_injected(fake_mempalace, tmp_path, caplog):
    """``memory recall`` at INFO, on both surfaces — the founder's explicit one-line-per-wake ask.

    It is the A/B: without ``rerank=`` and ``pool=`` on a shipped line, whether the reranker helped
    is a question nobody outside the box can answer.
    """
    _, searcher = fake_mempalace
    searcher.result = {"results": hits(20)}
    palace = tmp_path / "palace"
    palace.mkdir()
    provider = MemPalaceMemoryProvider(palace_path=palace, reranker=_always_picks([2, 1]))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        provider.search("q", 2, surface=SURFACE_TOOL)

    line = next(r for r in caplog.records if r.getMessage().startswith("memory recall"))
    assert line.levelno == logging.INFO
    message = line.getMessage()
    assert "surface=tool" in message
    assert "rerank=on" in message
    assert "pool=20" in message
    assert "injected=2" in message
    assert "chars=16" in message  # "memory 2" + "memory 1", the chunk text only
    assert "duration=" in message


def test_a_rerank_off_agent_says_so_and_emits_no_rerank_line(fake_mempalace, tmp_path, caplog):
    _, searcher = fake_mempalace
    searcher.result = {"results": hits(3)}
    palace = tmp_path / "palace"
    palace.mkdir()

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        MemPalaceMemoryProvider(palace_path=palace).search("q", 3, surface=SURFACE_TURN0)

    messages = [r.getMessage() for r in caplog.records]
    assert any("memory recall" in m and "rerank=off" in m for m in messages)
    assert not any(("purpose=memory" in m) for m in messages)


# === Off by absence ===========================================================


def test_rerank_off_keeps_the_head_of_the_unranked_ask(fake_mempalace, tmp_path):
    """The regression bar: no model configured → one search at the unranked headroom (issue #611),
    never the reranker's pool, and the first ``k`` of its ranking in its own order."""
    _, searcher = fake_mempalace
    searcher.result = {"results": hits(9)}
    palace = tmp_path / "palace"
    palace.mkdir()

    out = MemPalaceMemoryProvider(palace_path=palace).search("q", 3, surface=SURFACE_TURN0)

    (query,) = searcher.queries
    assert query[2] == {
        "n_results": _UNRANKED_HEADROOM * 3,
        "candidate_strategy": "union",
        "max_distance": 2.0,  # issue #625: the same on either path
    }
    assert _UNRANKED_HEADROOM * 3 != pool_size(3)
    assert [hit["text"] for hit in out] == ["memory 1", "memory 2", "memory 3"]


def test_no_model_configured_is_no_reranker(monkeypatch):
    monkeypatch.delenv(RERANK_MODEL_VAR, raising=False)
    assert reranker_from_env() is None
    monkeypatch.setenv(RERANK_MODEL_VAR, "   ")  # set-but-blank is still unconfigured
    assert reranker_from_env() is None


def test_a_configured_model_binds_a_reranker(monkeypatch):
    monkeypatch.setenv(RERANK_MODEL_VAR, MODEL)
    monkeypatch.setenv(RERANK_API_KEY_VAR, FAKE_KEY)
    monkeypatch.setenv(RERANK_PROVIDERS_VAR, "deepinfra, baseten ,")
    bound = reranker_from_env()
    assert bound is not None
    assert bound.model == MODEL
    assert bound.providers == PROVIDERS


def test_provider_slugs_keep_their_order_and_drop_the_blanks():
    assert providers_from_env(" deepinfra ,baseten,, ") == ("deepinfra", "baseten")
    assert providers_from_env(None) == ()
    assert providers_from_env("") == ()


# === The base URL: a regional host, or exactly today's request (issue #651) ====

#: OpenRouter's own default host — what the SDK calls when it is given no ``server_url``.
GLOBAL_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
#: A regional host, where OpenRouter routes only to endpoints inside the region.
REGIONAL_BASE_URL = "https://us.openrouter.ai/api/v1"
REGIONAL_CHAT_URL = f"{REGIONAL_BASE_URL}/chat/completions"


def _rerank_env(**overrides):
    env = {RERANK_MODEL_VAR: MODEL, RERANK_API_KEY_VAR: FAKE_KEY, RERANK_PROVIDERS_VAR: "deepinfra"}
    env.update(overrides)
    return {key: value for key, value in env.items() if value is not None}


@pytest.mark.parametrize("value", [None, "", "   "], ids=["absent", "empty", "blank"])
def test_no_base_url_leaves_the_reranker_on_the_sdks_own_host(value):
    bound = reranker_from_env(_rerank_env(**{RERANK_BASE_URL_VAR: value}))
    assert bound is not None
    assert bound.base_url is None
    assert bound.fault is None


def test_a_base_url_binds_trimmed():
    bound = reranker_from_env(_rerank_env(**{RERANK_BASE_URL_VAR: f"  {REGIONAL_BASE_URL}  "}))
    assert bound is not None
    assert bound.base_url == REGIONAL_BASE_URL
    assert bound.fault is None


@pytest.mark.parametrize(
    "value", ["us.openrouter.ai/api/v1", "ftp://us.openrouter.ai/api/v1", "https://"]
)
def test_a_base_url_that_is_not_one_is_config_class_and_calls_nothing(router, caplog, value):
    """Left to the transport, a host with no scheme fails as a *transport* error on every call —
    WARNING, the class that heals itself, which this one never would. So it pages instead."""
    route = router.route().mock(return_value=httpx.Response(200, json=completion(picks(1))))
    bound = reranker_from_env(_rerank_env(**{RERANK_BASE_URL_VAR: value}))

    assert bound is not None
    assert bound.fault == "config:invalid_base_url"
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = bound.rerank("q", hits(3), 2, surface=SURFACE_TOOL)

    assert not route.called
    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2"]
    assert _reason_of(caplog.records) == (logging.ERROR, "config:invalid_base_url")


def _sent(base_url):
    """The one request a production-built reranker sends, with ``base_url`` set or not."""
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as mock:
        routes = {
            url: mock.post(url).mock(return_value=httpx.Response(200, json=completion(picks(1))))
            for url in (GLOBAL_CHAT_URL, REGIONAL_CHAT_URL)
        }
        bound = reranker_from_env(_rerank_env(**{RERANK_BASE_URL_VAR: base_url}))
        try:
            bound.rerank("what was that endpoint", hits(20), 1, surface=SURFACE_TURN0)
        finally:
            bound.close()
        called = [url for url, route in routes.items() if route.called]
        assert len(called) == 1, called
        return called[0], mock.calls.last.request


def test_a_base_url_moves_the_host_and_nothing_else():
    """Unset is today's request, byte for byte; set, the same bytes go to the regional host.

    Built through `reranker_from_env` with no injected client, because the client the SDK builds
    from ``server_url`` is the thing under test — an injected one would carry its own host and
    prove nothing about the setting.
    """
    default_url, default = _sent(None)
    regional_url, regional = _sent(REGIONAL_BASE_URL)

    assert default_url == GLOBAL_CHAT_URL
    assert regional_url == REGIONAL_CHAT_URL
    assert regional.content == default.content
    assert {k: v for k, v in regional.headers.items() if k != "host"} == {
        k: v for k, v in default.headers.items() if k != "host"
    }


# === Failure classes ==========================================================


def _reason_of(records):
    line = llm_lines(records)[0]
    reason = line.getMessage().partition("reason=")[2].split(" ")[0]
    return line.levelno, reason


@pytest.mark.parametrize(
    ("status", "message", "level", "reason"),
    [
        (401, "bad key", logging.ERROR, "config:auth"),
        (403, "forbidden", logging.ERROR, "config:auth"),
        (402, "insufficient credits", logging.ERROR, "config:billing"),
        (404, "no such model", logging.ERROR, "config:model_not_found"),
        # The two routing refusals (issue #651), in the words the live endpoint sent on 2026-10-05:
        # both 404, both configuration, each named for its cause rather than a missing model.
        (
            404,
            "No endpoints found supporting your data region.",
            logging.ERROR,
            "config:no_region_endpoint",
        ),
        (
            404,
            (
                "No allowed providers are available for the selected model. Providers serving "
                "z-ai/glm-5.3-flash: sail-research, deepinfra, but your request's provider.only "
                "preference permits only: streamlake."
            ),
            logging.ERROR,
            "config:no_allowed_providers",
        ),
        (429, "slow down", logging.WARNING, "rate_limited"),
        (500, "oops", logging.WARNING, "server_error"),
        (418, "teapot", logging.WARNING, "api_error"),
    ],
)
def test_a_provider_fault_is_classified_and_logged_at_its_class(
    router, caplog, status, message, level, reason
):
    """Config-class pages; runtime-class does not. A fault filed wrong is a dead reranker nobody sees."""
    router.post(CHAT_URL).mock(return_value=httpx.Response(status, json=error(status, message)))
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = reranker().rerank("q", hits(20), 2, surface=SURFACE_TOOL)

    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2"]  # always falls back
    assert _reason_of(caplog.records) == (level, reason)
    assert_failed_call(
        llm_lines(caplog.records)[0].getMessage(),
        provider="openrouter",
        purpose="memory",
        kind="rerank",
        model=MODEL,
        reason=reason,
    )


def test_a_timeout_is_distinguished_from_a_transport_failure(router, caplog):
    """The SDK collapses both into one class; the taxonomy wants *we waited* apart from *we never got there*."""
    router.post(CHAT_URL).mock(side_effect=httpx.ReadTimeout("too slow"))
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        reranker().rerank("q", hits(20), 2, surface=SURFACE_TOOL)
    assert _reason_of(caplog.records) == (logging.WARNING, "timeout")

    caplog.clear()
    router.post(CHAT_URL).mock(side_effect=httpx.ConnectError("no route"))
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        reranker().rerank("q", hits(20), 2, surface=SURFACE_TOOL)
    assert _reason_of(caplog.records) == (logging.WARNING, "transport")


def test_an_unparseable_answer_is_runtime_class(router, caplog):
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion("nope")))
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        reranker().rerank("q", hits(20), 2, surface=SURFACE_TOOL)
    level, reason = _reason_of(caplog.records)
    assert (level, reason) == (logging.WARNING, "parse")
    # It still cost money, so the line still carries what it cost.
    assert "cost=0.000846" in llm_lines(caplog.records)[0].getMessage()


def test_an_unexpected_internal_failure_still_falls_back(caplog):
    """The promise is structural: no exception leaves `rerank`, whatever raised it.

    Both callers happen to be guarded — `_wake._memory_context` catches, and the engine turns a tool
    exception into a tool result — which is exactly why this cannot be left to them: a reranker
    fault escaping here would read as *memory itself* failing, and the agent would lose the hits the
    palace had already found for it.
    """

    class _Exploding(MemPalaceReranker):
        def _pick(self, query, hits, k, *, surface):
            raise RuntimeError("the SDK did something new")

    subject = _Exploding(model=MODEL, api_key=FAKE_KEY, providers=PROVIDERS)
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = subject.rerank("q", hits(20), 2, surface=SURFACE_TOOL)

    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2"]
    assert _reason_of(caplog.records) == (logging.WARNING, "internal")


def test_a_missing_key_is_config_class_and_never_calls_the_model(router, caplog):
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(picks(1))))
    dead = MemPalaceReranker(model=MODEL, fault="config:missing_api_key")

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = dead.rerank("q", hits(20), 2, surface=SURFACE_TURN0)

    assert not route.called
    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2"]
    assert _reason_of(caplog.records) == (logging.ERROR, "config:missing_api_key")


def test_a_model_with_no_key_or_no_providers_is_a_fault_not_a_none(monkeypatch, caplog):
    """Configured-and-dead is loud; unconfigured is a choice. They must never be the same object."""
    monkeypatch.setenv(RERANK_MODEL_VAR, MODEL)
    monkeypatch.delenv(RERANK_API_KEY_VAR, raising=False)
    monkeypatch.setenv(RERANK_PROVIDERS_VAR, "deepinfra")
    assert reranker_from_env() is not None

    monkeypatch.setenv(RERANK_API_KEY_VAR, FAKE_KEY)
    monkeypatch.delenv(RERANK_PROVIDERS_VAR, raising=False)
    dead = reranker_from_env()
    assert dead is not None
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        assert [hit["text"] for hit in dead.rerank("q", hits(3), 2, surface=SURFACE_TOOL)] == [
            "memory 1",
            "memory 2",
        ]
    assert _reason_of(caplog.records) == (logging.ERROR, "config:missing_providers")


def test_a_config_fault_is_reported_once_per_wake(router, caplog):
    """ERROR once, then quiet: one defect must not become a storm on a chatty wake.

    "Once per wake" is exactly the life of the provider object — it is built once per wake — so the
    repeats drop to DEBUG rather than being counted or timestamped.
    """
    router.post(CHAT_URL).mock(return_value=httpx.Response(401, json=error(401, "bad key")))
    subject = reranker()

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        for _ in range(3):
            subject.rerank("q", hits(20), 2, surface=SURFACE_TOOL)

    levels = [
        r.levelno
        for r in caplog.records
        if r.getMessage().startswith("llm end ")
        and "purpose=memory" in r.getMessage()
        and not is_retry(r.getMessage())
    ]
    assert levels == [logging.ERROR, logging.DEBUG, logging.DEBUG]


def test_a_rerank_fault_never_raises_into_the_tool_result(fake_mempalace, tmp_path, router):
    """The worst outcome of a broken reranker is the retrieval the agent had before it existed."""
    _, searcher = fake_mempalace
    searcher.result = {"results": hits(20)}
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(500, json=error(500, "upstream fell over"))
    )
    palace = tmp_path / "palace"
    palace.mkdir()
    provider = MemPalaceMemoryProvider(palace_path=palace, reranker=reranker())

    answer = provider.tools()[0].run(query="anything")

    assert "- memory 1" in answer


# === Helpers ==================================================================


def _always_picks(numbers):
    """A reranker double that returns a fixed ranking without any client at all."""

    class _Fixed(MemPalaceReranker):
        def _pick(self, query, hits, k, *, surface):
            return list(numbers)

    return _Fixed(model=MODEL, api_key=FAKE_KEY, providers=PROVIDERS)


def test_a_rerank_attempt_logs_exactly_one_llm_line_and_the_cost_only_once(router, caplog):
    """The grammar's own invariant (issue #485): one line per attempt, one line per dollar.

    The reranker's spend used to live on a head of its own, which kept it out of the main-model
    rollup at the price of a second grammar. Moving it onto the `llm` line is only safe if the old
    line is *gone* — two lines for one event would double-count the call and put its dollar in two
    categories at once, which is exactly what the dashboard's four-way spend split cannot survive.
    """
    body = completion(picks(*range(1, 9)))
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        reranker().rerank("q", hits(20), 8, surface=SURFACE_TURN0)

    llm = [
        r
        for r in caplog.records
        if r.getMessage().startswith("llm end ") and not is_retry(r.getMessage())
    ]
    costed = [r for r in caplog.records if "cost=" in r.getMessage()]
    assert len(llm) == 1
    assert costed == llm  # the dollar is on that line and on no other
    assert not [r for r in caplog.records if "mempalace rerank" in r.getMessage()]


# === The bounded retry (issue #506) ===========================================
#
# Four live reranks fell back to plain hybrid on 2026-09-16, every one of them a transient 429 that
# cleared in about a second — one of them while a sibling agent's rerank succeeded on another
# endpoint in the same second. The founder's ruling: a rerank that waits up to three seconds and
# works beats one that silently runs without the rerank.


def rate_limited(retry_after=None, *, upstream="Parasail", attempt=1):
    """A 429 exactly as OpenRouter answers one, metadata block and all.

    The body matters as much as the status here: ``error.metadata.provider_code`` and
    ``openrouter_metadata`` are the fields the fallback line was missing, and the request already
    asks for the metadata on every call (`ROUTING_METADATA_HEADER`).
    """
    headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
    body = {
        "error": {"message": "rate limited", "code": 429, "metadata": {"provider_code": "429"}},
        "openrouter_metadata": {
            "attempt": attempt,
            "attempts": [{"provider": upstream, "model": MODEL, "status": 429}],
        },
    }
    return httpx.Response(429, json=body, headers=headers)


def test_a_transient_429_is_waited_out_and_the_rerank_still_happens(router, caplog):
    """The whole feature: one wait, and the agent gets its reranked memories instead of the hybrid's.

    The first attempt is refused and the second answers, so the rerank *worked* — and the journal
    says both things: one ``llm`` line with ``outcome=ok``, and one ``outcome=retrying`` WARNING naming the
    upstream that refused. A fallback that silently recovered would be indistinguishable from a
    rerank that never stumbled.
    """
    router.post(CHAT_URL).mock(
        side_effect=[rate_limited(), httpx.Response(200, json=completion(picks(11, 3)))]
    )
    delays, spy = _no_sleep()

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = reranker(sleep=spy).rerank("q", hits(20), 2, surface=SURFACE_TURN0)

    assert [hit["text"] for hit in chosen] == ["memory 11", "memory 3"]
    assert delays == [1.0]
    assert len(llm_lines(caplog.records)) == 1  # one rerank, one call line, whatever it took
    assert "outcome=ok" in llm_lines(caplog.records)[0].getMessage()
    retried = retry_lines(caplog.records)
    assert len(retried) == 1
    assert retried[0].levelno == logging.WARNING
    for field in (
        "attempt=1/3",
        "reason=rate_limited",
        "provider_code=429",
        "routing_attempts=Parasail:429",
    ):
        assert field in retried[0].getMessage(), retried[0].getMessage()


def test_the_duration_the_line_reports_is_what_the_agent_actually_waited(router, caplog):
    """``duration=`` covers the sleeps and the dead attempt, because that is what a wake paid.

    The one test here that uses the **real** `time.sleep` — the default this class takes when nobody
    injects one — because an injected no-op would prove the schedule while leaving the question this
    asserts (does the wait reach the line?) untested. ``Retry-After: 0.05`` keeps it honest and fast.
    """
    router.post(CHAT_URL).mock(
        side_effect=[rate_limited(retry_after=0.05), httpx.Response(200, json=completion(picks(1)))]
    )
    started = time.monotonic()

    subject = MemPalaceReranker(
        client=OpenRouter(api_key=FAKE_KEY, server_url=BASE_URL, retry_config=None),
        model=MODEL,
        api_key=FAKE_KEY,
        providers=PROVIDERS,
    )
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        subject.rerank("q", hits(20), 1, surface=SURFACE_TURN0)

    assert time.monotonic() - started >= 0.05  # it really slept
    message = llm_lines(caplog.records)[0].getMessage()
    duration = message.partition("duration=")[2].partition("s")[0]
    assert float(duration) >= 0.05, message


def test_a_vendors_retry_after_is_honored_over_the_schedule(router):
    router.post(CHAT_URL).mock(
        side_effect=[rate_limited(retry_after=1), httpx.Response(200, json=completion(picks(1)))]
    )
    delays, spy = _no_sleep()

    reranker(sleep=spy).rerank("q", hits(20), 1, surface=SURFACE_TURN0)

    assert delays == [1.0]


def test_a_retry_after_past_the_budget_is_clamped_and_the_retry_still_goes(router):
    """OpenRouter re-routes on the re-issue, so one limited upstream's 30 seconds is not our wait."""
    router.post(CHAT_URL).mock(
        side_effect=[rate_limited(retry_after=30), httpx.Response(200, json=completion(picks(1)))]
    )
    delays, spy = _no_sleep()

    chosen = reranker(sleep=spy).rerank("q", hits(20), 1, surface=SURFACE_TURN0)

    assert delays == [RETRY_BUDGET_SECONDS]
    assert [hit["text"] for hit in chosen] == ["memory 1"]


def test_three_429s_exhaust_the_bound_and_fall_back_naming_the_upstream(router, caplog):
    """A genuinely refused rerank still degrades to hybrid — and now says *who* refused.

    Every one of the four live fallbacks logged the adapter's own fixed sentence, which names
    nobody; 429s are excluded from OpenRouter's published uptime statistics, so this line is the
    only place the offending endpoint can ever be seen.
    """
    route = router.post(CHAT_URL).mock(return_value=rate_limited(upstream="CoreWeave", attempt=2))
    delays, spy = _no_sleep()

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = reranker(sleep=spy).rerank("q", hits(20), 2, surface=SURFACE_TOOL)

    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2"]  # the hybrid's own order
    assert route.call_count == 3  # 1 + RETRY_ATTEMPTS
    assert sum(delays) <= RETRY_BUDGET_SECONDS
    assert len(retry_lines(caplog.records)) == 2  # one per *retried* attempt, not per attempt
    final = llm_lines(caplog.records)
    assert len(final) == 1
    message = final[0].getMessage()
    for field in (
        "outcome=failed",
        "attempt=3/3",
        "reason=rate_limited",
        "provider_code=429",
        "routing_attempt=2",
        "routing_attempts=CoreWeave:429",
    ):
        assert field in message, message


def test_a_config_class_fault_is_never_waited_out(router, caplog):
    """Dead until a human acts — so a retry spends a call *and delays the ERROR that pages*."""
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(401, json=error(401, "bad key")))
    delays, spy = _no_sleep()

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        reranker(sleep=spy).rerank("q", hits(20), 2, surface=SURFACE_TOOL)

    assert route.call_count == 1
    assert delays == []
    assert retry_lines(caplog.records) == []
    assert _reason_of(caplog.records) == (logging.ERROR, "config:auth")


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("No endpoints found supporting your data region.", "config:no_region_endpoint"),
        (
            (
                "No allowed providers are available for the selected model. Providers serving "
                "z-ai/glm-5.3-flash: inceptron, but your request's provider.only preference permits "
                "only: deepinfra."
            ),
            "config:no_allowed_providers",
        ),
    ],
)
def test_a_routing_refusal_is_never_waited_out(router, caplog, message, reason):
    """A region with no endpoint, or a provider list that permits none there, refuses the same
    request the same way until someone changes the setting (issue #651) — so it is asked once."""
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(404, json=error(404, message)))
    delays, spy = _no_sleep()

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        chosen = reranker(sleep=spy).rerank("q", hits(20), 2, surface=SURFACE_TOOL)

    assert [hit["text"] for hit in chosen] == ["memory 1", "memory 2"]
    assert route.call_count == 1
    assert delays == []
    assert retry_lines(caplog.records) == []
    assert _reason_of(caplog.records) == (logging.ERROR, reason)


def test_an_unusable_answer_is_not_retried(router, caplog):
    """``parse`` is not a transport fault: the model answered, and asking again buys the same answer."""
    route = router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion("nope")))
    delays, spy = _no_sleep()

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        reranker(sleep=spy).rerank("q", hits(20), 2, surface=SURFACE_TOOL)

    assert route.call_count == 1
    assert delays == []
    assert retry_lines(caplog.records) == []
