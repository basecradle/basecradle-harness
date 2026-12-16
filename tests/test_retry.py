"""The shared bounded retry (issue #506) — the policy, the budget, and the head that must not match.

Three things are pinned here and each has an "obviously fine" broken form.

**The gate is the reason vocabulary, and it is pinned against its producers.** `RETRYABLE_REASONS`
is a set of words, not of exception classes, because the words are what the fleet's dashboards read.
A set that drifted from `_rerank._fault_of` / `_retry.fault_slug` would describe a policy nothing
implements — retrying nothing, or retrying a config fault that is dead until a human acts — and no
test anywhere else would fail.

**The budget is a total, not a per-wait cap.** What the agent pays is the sum, so that is what is
bounded; a per-retry limit with an unbounded count is the shape this replaced.

**The retry line must not be read as a call.** The fleet keys its whole model-call family on the
literal `` llm end provider=``, so the NOC's own expressions are run here against real lines from the
real emitters. A head that *looks* safe is not the same as one checked against the regex that reads
it — this repo has already paid for that distinction twice (issues #414, #504).
"""

from __future__ import annotations

import logging
import re

import httpx
import pytest
import respx

from basecradle_harness._engine import _reason as engine_reason
from basecradle_harness._exceptions import (
    ProviderAuthError,
    ProviderBillingError,
    ProviderConnectionError,
    ProviderContextLengthError,
    ProviderPayloadTooLargeError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderTruncatedError,
)
from basecradle_harness._observability import (
    HELPER,
    LOG_FORMAT,
    MAIN,
    MEMORY,
    NO_COLOR_ENV,
    log_llm_call,
)
from basecradle_harness._rerank import RERANK_KIND
from basecradle_harness._rerank import _fault_of as rerank_fault_of
from basecradle_harness._retry import (
    RETRY_ATTEMPTS,
    RETRY_BACKOFF,
    RETRY_BUDGET_SECONDS,
    RETRYABLE_REASONS,
    Retry,
    connection_reason,
    diagnostics,
    retryable,
)
from basecradle_harness._retry import fault_slug as describer_fault_of
from tests.conftest import is_retry

#: The NOC's model-call gate, byte-for-byte as `basecradle-noc` ``observability/ai-box.json`` spells
#: it. Every column in the family is anchored on it — ``llm_calls`` (and therefore the *Log
#: Extraction Broken* alert's denominator), ``llm_purpose``, ``llm_kind``, ``model``, ``endpoint``,
#: ``llm_duration_s``, and the ``memory_*`` / ``helper_*`` / ``main_*`` families that AND it with a
#: ``purpose=``. ClickHouse's ``match()`` is a partial match, which is what `re.search` is. Since
#: basecradle-noc#2028 the gate reads both spellings of the head and never a start line (issue #1102);
#: the part before the head (the severity, a color escape) is the line's own start.
LLM_CALL_GATE = r" llm (?:end )?provider="
PURPOSE_MEMORY = r"purpose=memory"
PURPOSE_HELPER = r"purpose=helper"

#: The other expressions a new line class can move by accident, each ungated or gated on something
#: a retry line might plausibly grow into. A retry line must move **none** of them.
MEMORY_OUTCOME = r"outcome=(ok|fallback)"
MEMORY_DURATION = r"duration=([0-9.]+)s"
RERANK_ON = r" rerank=on"
STAGE_LABEL = r"stage=([a-z_]+)"
SOURCE_LABEL = r"source=([A-Za-z0-9_-]+)"
WAKE_OUTCOME_GATE = r"stage=|event=wake_end|wake end| tool end name="


def record(level: int, message: str) -> str:
    """One line as journald receives it — the severity token the fleet's ``level`` column reads.

    The NOC matches over the whole message, so a test that matched a bare ``message`` would be
    asking a different question than the dashboard asks.
    """
    return LOG_FORMAT % {"levelname": logging.getLevelName(level), "message": message}


def lines(caplog) -> list[str]:
    return [record(r.levelno, r.getMessage()) for r in caplog.records]


def retry_line(caplog) -> str:
    return next(line for line in lines(caplog) if is_retry(line))


def rerank_llm_line(caplog) -> str:
    return next(line for line in lines(caplog) if re.search(LLM_CALL_GATE, line))


def _no_sleep():
    delays: list[float] = []
    return delays, delays.append


def rate_limit(retry_after=None, **diagnostics_kwargs):
    return ProviderRateLimitError(
        "OpenRouter rate-limited the request (HTTP 429).",
        status_code=429,
        retry_after=retry_after,
        **diagnostics_kwargs,
    )


def retry(**kwargs):
    kwargs.setdefault("provider", "openrouter")
    kwargs.setdefault("model", "z-ai/glm-5.3-flash")
    kwargs.setdefault("purpose", MEMORY)
    kwargs.setdefault("kind", RERANK_KIND)
    kwargs.setdefault("extra", {"surface": "turn0"})
    return Retry(**kwargs)


# === The gate: what is retried, and what is never ============================


def _chained(exc: ProviderConnectionError, cause: BaseException) -> ProviderConnectionError:
    """A transport error carrying the cause its adapter chained — the shape `connection_reason` reads."""
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (rate_limit(), "rate_limited"),
        (ProviderServerError("oops", status_code=503), "server_error"),
        (ProviderResponseError("EOF while parsing a value"), "invalid_response"),
        (ProviderTruncatedError("stopped at the output cap inside a tool call"), "truncated"),
        (ProviderConnectionError("no route"), "transport"),
        (
            _chained(ProviderConnectionError("timed out"), httpx.ReadTimeout("read")),
            "timeout",
        ),
    ],
)
def test_every_retryable_reason_is_one_a_producer_actually_emits(exc, reason):
    """The set is pinned against the taxonomy it gates, in **all three** spellings of it.

    `RETRYABLE_REASONS` is words, and words drift. A reason a `_fault_of` stopped emitting would
    leave this policy describing retries that can never happen — a dead mechanism that fails no
    test, which is this repo's Green-While-Absent shape one level down.

    **The engine is in this list now, and that is the whole of issue #545.** It was absent because
    it had no producer to pin: it caught three exception classes and `ProviderConnectionError` was
    not one, so ``timeout`` and ``transport`` sat in the gate above with nothing on the brain path
    able to reach them — the set describing a policy two call sites implemented and the third could
    not. A word is only retryable if some ``except`` can hand it over.
    """
    assert rerank_fault_of(exc) == (reason, False)
    assert describer_fault_of(exc) == reason
    assert engine_reason(exc) == reason
    assert reason in RETRYABLE_REASONS
    assert retryable(reason)


def test_one_fault_gets_one_word_however_deep_its_adapter_buried_the_cause():
    """The adapters chain at different depths; the word must not.

    `openrouter` chains the raw transport failure, `openai` chains its SDK's own wrapper around one.
    A read at depth 1 answers correctly on one provider and calls the other a ``transport`` fault —
    the decided-by-nobody asymmetry between adapters that issue #545 exists to remove, reappearing
    inside the fix for it. (The real chains are pinned against the SDKs in `test_provider.py`.)
    """
    wrapped = RuntimeError("the SDK's own wrapper, which names no timeout")
    wrapped.__cause__ = httpx.ReadTimeout("The read operation timed out")

    assert connection_reason(_chained(ProviderConnectionError("x"), wrapped)) == "timeout"
    assert (
        connection_reason(_chained(ProviderConnectionError("x"), httpx.ReadTimeout("y")))
        == "timeout"
    )


def test_a_timeout_is_recognized_by_what_it_calls_itself_not_by_which_package_defines_it():
    """The bug the first draft of issue #545 shipped, pinned so it cannot come back.

    ``isinstance(cause, httpx.TimeoutException)`` is the obvious spelling and it is **wrong for the
    `openai` path**: since its 3.0 that SDK runs on HTTPX2, whose `ReadTimeout` is a different
    distribution's class and no subclass of `httpx`'s. A real OpenAI read timeout therefore logged
    ``reason=transport`` with nothing failing anywhere. Importing every family instead would put a
    list of HTTP client packages in the core, one of them an optional extra, and a fourth family
    would drop out of it silently — so the test is what a timeout **calls itself**.
    """

    class Timeout(Exception):
        """A fourth family's base class, spelled bare — the way ``requests`` spells its own."""

    class ReadTimeout(Timeout):
        """Its concrete leaf, which is what an adapter would actually chain."""

    class ConnectionRefused(Exception):
        """A transport failure that is not a timeout — the other half of the distinction."""

    assert connection_reason(_chained(ProviderConnectionError("x"), ReadTimeout())) == "timeout"
    assert connection_reason(_chained(ProviderConnectionError("x"), TimeoutError())) == "timeout"
    assert (
        connection_reason(_chained(ProviderConnectionError("x"), ConnectionRefused()))
        == "transport"
    )


def test_a_cause_chain_that_says_nothing_reads_as_transport_and_always_terminates():
    """The fallback is the broader, safer word — and both are retryable, so a misread costs a less
    precise line and never a lost retry. The walk is bounded because a cause chain can be circular,
    and a log word is not worth an infinite loop (the native xAI gRPC path has no ``httpx`` in its
    chain at all, which is the one stated case that reads ``transport`` by omission)."""
    assert connection_reason(ProviderConnectionError("no cause")) == "transport"
    assert (
        connection_reason(_chained(ProviderConnectionError("x"), OSError("no route")))
        == "transport"
    )

    loop = ProviderConnectionError("a")
    other = ProviderConnectionError("b")
    loop.__cause__ = other
    other.__cause__ = loop

    assert connection_reason(loop) == "transport"  # terminates rather than spinning


def test_the_reason_set_is_exactly_the_runtime_faults_a_second_request_can_fix():
    """Named one by one, because each exclusion is a decision rather than an omission."""
    assert RETRYABLE_REASONS == {
        "rate_limited",
        "server_error",
        "transport",
        "timeout",
        "invalid_response",
        # A tool call cut off at the output cap (issue #788): a runaway belongs to one generation,
        # and the incident's own retry answered in 3.9 s on another endpoint.
        "truncated",
    }


@pytest.mark.parametrize(
    "exc",
    [
        ProviderAuthError("bad key", status_code=401),
        ProviderBillingError("no credit", status_code=402),
        ProviderContextLengthError("too long", status_code=400),
        ProviderPayloadTooLargeError("too big", status_code=413),
    ],
)
def test_a_fault_a_retry_cannot_fix_is_never_retried(exc):
    """Config-class is dead until a human acts; the deterministic pair fails identically forever.

    Both would spend a call to receive the identical refusal — and the config half would *delay the
    ERROR that pages* while doing it, which is worse than useless.
    """
    reason, is_config = rerank_fault_of(exc)
    delays, spy = _no_sleep()

    assert retry(sleep=spy).again(exc, reason=reason, is_config=is_config) is False
    assert delays == []


def test_a_parse_failure_is_not_a_transport_fault():
    """The model answered; it answered unusably. Asking again buys the same unusable answer.

    The distinction from ``invalid_response`` is real and is the reason both words exist: that one
    is the SDK failing on a body that never arrived whole.
    """
    assert "parse" not in RETRYABLE_REASONS
    assert retryable("parse") is False
    assert retryable("invalid_response") is True


def test_a_config_prefixed_reason_is_refused_even_if_someone_adds_its_bare_word():
    """The `is_config` flag is not redundant with the set — it is the second lock on the same door."""
    assert retryable("rate_limited", is_config=True) is False


# === The budget ==============================================================


def test_the_default_schedule_spends_the_budget_and_never_more():
    """Two retries, 1s then 2s — exactly `RETRY_BUDGET_SECONDS`, by construction not by luck."""
    assert sum(RETRY_BACKOFF) == RETRY_BUDGET_SECONDS
    assert len(RETRY_BACKOFF) == RETRY_ATTEMPTS

    delays, spy = _no_sleep()
    bounded = retry(sleep=spy)

    assert bounded.again(rate_limit(), reason="rate_limited") is True
    assert bounded.again(rate_limit(), reason="rate_limited") is True
    assert bounded.again(rate_limit(), reason="rate_limited") is False  # attempts exhausted
    assert delays == [1.0, 2.0]
    assert sum(delays) <= RETRY_BUDGET_SECONDS


def test_the_vendors_retry_after_wins_over_the_schedule():
    delays, spy = _no_sleep()

    assert retry(sleep=spy).again(rate_limit(retry_after=0.25), reason="rate_limited") is True
    assert delays == [0.25]


def test_a_retry_after_past_the_budget_is_clamped_and_still_retried():
    """Giving up there would let one vendor's bad minute defeat the whole call.

    OpenRouter re-routes on the re-issued request, so the wait a limited upstream asked for is not
    the wait a *different* pinned upstream needs — the issue #468 lesson, one layer up.
    """
    delays, spy = _no_sleep()
    bounded = retry(sleep=spy)

    assert bounded.again(rate_limit(retry_after=30), reason="rate_limited") is True
    assert delays == [RETRY_BUDGET_SECONDS]
    # The budget is spent, so the second retry is issued immediately rather than not at all: the
    # attempt count is what bounds the loop, and the wait is what the budget bounds.
    assert bounded.again(rate_limit(retry_after=30), reason="rate_limited") is True
    assert delays == [RETRY_BUDGET_SECONDS]  # a zero wait is not slept at all


@pytest.mark.parametrize("hint", [0, -5, True, "soon", None])
def test_an_unusable_retry_after_falls_back_to_the_schedule(hint):
    """A vendor's number reaches us through an SDK, so it is checked rather than trusted.

    ``True`` is the one worth naming: a bool is an ``int`` in Python and would have slept for a
    second on a value that is not a duration at all.
    """
    delays, spy = _no_sleep()

    assert retry(sleep=spy).again(rate_limit(retry_after=hint), reason="rate_limited") is True
    assert delays == [RETRY_BACKOFF[0]]


def test_a_retry_that_never_happened_writes_no_line(caplog):
    """A WARNING for an event that did not occur is a journal that lies about its own quiet."""
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        retry(sleep=lambda _s: None).again(
            ProviderAuthError("bad key", status_code=401), reason="config:auth", is_config=True
        )

    assert lines(caplog) == []


# === The diagnostics =========================================================


def test_the_vendors_own_account_rides_every_failed_attempt(caplog):
    """Without it a fallback says only what the adapter's fixed sentence says, which names nobody.

    A 429 on a paid model is the **upstream** refusing, and OpenRouter excludes 429s from its
    published uptime statistics — so this line is the only place the offending endpoint can ever be
    seen.
    """
    exc = rate_limit(
        retry_after=1,
        provider_code="429",
        routing_attempt=2,
        routing_attempts="Parasail:429,CoreWeave:429",
    )
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        retry(sleep=lambda _s: None).again(exc, reason="rate_limited")

    line = retry_line(caplog)
    for field in (
        "attempt=1/3",
        "reason=rate_limited",
        "retry_after=1.00s",
        "provider_code=429",
        "routing_attempt=2",
        "attempts=Parasail:429,CoreWeave:429",
        "next_in=1.00s",
        "surface=turn0",
    ):
        assert field in line, line


def test_an_adapter_with_nothing_to_say_carries_nothing(caplog):
    """Every other adapter reports ``None``s, which `kv` omits — the line is what it always was."""
    assert diagnostics(ProviderServerError("oops", status_code=503)) == {
        "retry_after": None,
        "provider_code": None,
        "routing_attempt": None,
        "attempts": None,
        "call": None,
        "generation_id": None,
    }
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        retry(purpose=MAIN, kind=None, extra={}, sleep=lambda _s: None).again(
            ProviderServerError("oops", status_code=503), reason="server_error"
        )

    line = retry_line(caplog)
    assert "provider_code=" not in line and "attempts=" not in line and "retry_after=" not in line


def test_a_routing_attempt_of_zero_survives(caplog):
    """``0`` means *the router reached no provider at all* — the most diagnostic value there is."""
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        retry(sleep=lambda _s: None).again(rate_limit(routing_attempt=0), reason="rate_limited")

    assert "routing_attempt=0" in retry_line(caplog)


# === The head is shared: a retry is an outcome, and not a call ===============


#: The NOC's Phase A exclusion (basecradle-noc#1212), spelled as `ai-box.json` ANDs it onto every
#: column that counts, times or prices calls: a line on the head whose ``outcome`` is ``retrying``
#: or ``failed`` is not a call (issue #782). **No leading space**: the verdict token is colored on
#: every box (`_observability`, issue #414), so the byte before ``outcome=`` is an escape's, not a
#: space. `MEMORY_OUTCOME` and the NOC's ``wake_failed`` are unanchored for the same reason.
NOT_A_CALL = r"outcome=(retrying|failed)"


def counted(line: str, *gates: str) -> bool:
    """Would a call column gated on `LLM_CALL_GATE` and `gates` count this line?"""
    return all(re.search(g, line) for g in (LLM_CALL_GATE, *gates)) and not re.search(
        NOT_A_CALL, line
    )


@pytest.fixture(params=["colored", "no_color"])
def both_lines(request, caplog, monkeypatch):
    """A real retry line and a real final line, from the emitters production uses.

    Never hand-written strings: the whole point of this file is that the bytes the fleet reads are
    the bytes this package writes, and a fixture that spelled them itself would prove nothing about
    the emitter. Run both ways the fleet renders a line: colored (every box's default) and with
    ``NO_COLOR`` set, because a predicate that passes on one can miss the other.
    """
    if request.param == "colored":
        monkeypatch.delenv(NO_COLOR_ENV, raising=False)
    else:
        monkeypatch.setenv(NO_COLOR_ENV, "1")
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        retry(sleep=lambda _s: None).again(rate_limit(retry_after=1), reason="rate_limited")
        log_llm_call(
            provider="openrouter",
            purpose=MEMORY,
            kind=RERANK_KIND,
            model="z-ai/glm-5.3-flash",
            seconds=1.42,
            outcome="ok",
            extra={"surface": "turn0", "pool": 20, "picked": 10},
        )
    return retry_line(caplog), next(line for line in lines(caplog) if not is_retry(line))


def test_the_retry_line_is_on_the_head_and_counted_as_no_call(both_lines):
    """The NOC's own gate and its Phase A exclusion, run against both lines.

    A retry is one unit of model work at one outcome (issue #782), so it rides the one head. That it
    is not a call is now a verdict the line states (``outcome=retrying``), and every column that
    counts calls excludes it: counting it would inflate *Calls by Model*, drag a failure's wait into
    the duration average, and put a series nobody named on the rerank-outcomes chart.
    """
    retried, final = both_lines

    assert re.search(LLM_CALL_GATE, retried), retried
    assert not counted(retried) and not counted(retried, PURPOSE_MEMORY), retried
    assert counted(final) and counted(final, PURPOSE_MEMORY), final


def test_the_retry_line_moves_no_other_column(both_lines):
    """The columns a new outcome moves by accident are the ones that read it without the exclusion.

    A retry carries no outcome the outcome charts name, no duration (nothing was measured) and none
    of the router's or the probe's labels.
    """
    retried, _final = both_lines

    assert not re.search(MEMORY_OUTCOME, retried)  # `outcome=retrying` is not `ok|fallback`
    assert not re.search(MEMORY_DURATION, retried)  # no duration: nothing was measured
    assert not re.search(RERANK_ON, retried)  # `memory_rerank_on`'s denominator
    assert not re.search(STAGE_LABEL, retried)
    assert not re.search(SOURCE_LABEL, retried)
    assert not re.search(WAKE_OUTCOME_GATE, retried)
    assert "tokens_in=" not in retried and "cost=" not in retried  # no usage to price


def test_the_retry_line_is_a_warning_and_names_its_provider(both_lines):
    """WARNING because a retry is a degradation that recovered — not an error, not routine."""
    retried, _final = both_lines

    assert retried.startswith("WARNING llm end provider=openrouter ")
    assert "outcome=retrying" in retried


def test_a_helper_retry_reads_the_same_way(caplog):
    """One grammar for three purposes: a brain, a rerank and a describe retry are one grep."""
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        retry(
            purpose=HELPER,
            kind="image.describe",
            extra={"subject": "cat.png"},
            sleep=lambda _s: None,
        ).again(rate_limit(), reason="rate_limited")

    line = retry_line(caplog)
    assert "purpose=helper" in line and "kind=image.describe" in line and "subject=cat.png" in line
    assert not counted(line, PURPOSE_HELPER)


# === A vendor's deadline is a timeout, and not the harness's budget (issue #759) ================


def test_a_vendor_deadline_is_retried_once_and_never_named_as_the_harness_budget(caplog):
    """A gateway's 504 is retried as a timeout — once, with more time — but the deadline that ran
    out was the vendor's, so the line names no ``timeout=`` it cannot know."""
    gateway = ProviderTimeoutError(
        "OpenRouter's deadline ran out (HTTP 504): upstream timed out",
        status_code=504,
        vendor_deadline=True,
        provider_code="504",
    )
    bounded = retry(purpose=MAIN, kind=None, extra={}, sleep=lambda _s: None)
    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        assert bounded.again(gateway, reason="timeout", timed_out_after=60.0) is True
        assert bounded.again(gateway, reason="timeout", timed_out_after=120.0) is False
    line = retry_line(caplog)
    assert " reason=timeout " in line and " timeout_scale=" in line
    assert " timeout=" not in line and " next_timeout=" not in line
    assert " provider_code=504 " in line  # the router's own account still rides it


def test_the_harness_budget_is_named_when_it_was_the_one_that_ran_out(caplog):
    bounded = retry(purpose=MAIN, kind=None, extra={}, sleep=lambda _s: None)
    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        assert bounded.again(
            ProviderTimeoutError("read timed out"), reason="timeout", timed_out_after=60.0
        )
    line = retry_line(caplog)
    assert " timeout=60.00s " in line and " next_timeout=" in line


def test_a_tool_schema_refusal_the_adapter_could_not_recover_from_is_named():
    """Its own slug, never the catch-all (issue #782 review)."""
    from basecradle_harness._exceptions import ProviderToolSchemaError
    from basecradle_harness._retry import fault_slug

    exc = ProviderToolSchemaError("bad schema", tool_name="get_weather", reason="unsupported")
    assert fault_slug(exc) == "tool_schema"
    assert fault_slug(RuntimeError("adapter bug")) == "provider_error"


# === A vendor's error envelope is no call (issue #1029) =========================================

#: The NOC's ``llm_calls`` and ``llm_missing_tokens`` columns, byte for byte as basecradle-noc
#: ``observability/ai-box.json`` spells their message matches (ClickHouse's ``match`` is
#: `re.search`). Together they are the *Log Extraction Broken* alert: missing over calls, paged
#: above 0.5. Unlike `NOT_A_CALL` above, these read ``outcome=`` and ``tokens_in=`` only outside a
#: quoted value, which is the form the alert runs.
NOC_LLM_HEAD = (
    r"^(?:.[^] ]*[]] )?(?:[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,.]+ )?"
    r"(?:CRITICAL|ERROR|WARNING|INFO|DEBUG) (?:basecradle_router(?:[.][a-z_]+)* )?(?:PROBE )?"
    r"(?:[^ -~].[0-9;]*m)?llm end provider="
)
NOC_NOT_A_CALL = r'^([^"]*"[^"]*")*[^"]*outcome=(retrying|failed)'
NOC_HAS_TOKENS = r'^([^"]*"[^"]*")*[^"]*tokens_in=[0-9]+'


def _noc_columns(journal: list[str]) -> tuple[int, int]:
    """``(llm_calls, llm_missing_tokens)`` over `journal`, by the NOC's own expressions."""
    calls = [
        line
        for line in journal
        if re.search(NOC_LLM_HEAD, line) and not re.search(NOC_NOT_A_CALL, line)
    ]
    return len(calls), sum(1 for line in calls if not re.search(NOC_HAS_TOKENS, line))


@pytest.mark.parametrize("color", ["colored", "no_color"])
def test_the_burst_of_2026_11_26_replays_as_one_call_with_tokens(color, caplog, monkeypatch):
    """`count`'s wake at 09:08Z, replayed through the real emitters: the reranker's call answered
    with tokens, then the brain's three attempts, each answered with Refuseless's
    ``model_unavailable`` envelope. Before, each attempt wrote a billed ``fallback`` line with no
    tokens, so the NOC read four calls and three missing their tokens: the 0.75 that paged. Now
    the attempts write their decision lines only, and the wake is one call with its tokens."""
    from basecradle_harness import Message, OpenAIProvider, ToolRegistry
    from basecradle_harness._engine import Engine
    from tests.test_error_envelope import FAKE_KEY as REFUSELESS_KEY
    from tests.test_error_envelope import HOST, LIST, MODEL, MODEL_UNAVAILABLE, VENDOR
    from tests.test_rerank import CHAT_URL as RERANK_CHAT
    from tests.test_rerank import completion, hits, picks, reranker

    if color == "colored":
        monkeypatch.delenv(NO_COLOR_ENV, raising=False)
    else:
        monkeypatch.setenv(NO_COLOR_ENV, "1")
    brain = OpenAIProvider(
        MODEL, api_key=REFUSELESS_KEY, base_url=HOST, provider=VENDOR, surface="responses"
    )
    with (
        caplog.at_level(logging.DEBUG, logger="basecradle_harness"),
        respx.mock(assert_all_mocked=True, assert_all_called=False) as router,
    ):
        router.post(RERANK_CHAT).mock(return_value=httpx.Response(200, json=completion(picks(1))))
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(200, json=LIST))
        answered = router.post(f"{HOST}/responses").mock(
            return_value=httpx.Response(200, json=MODEL_UNAVAILABLE)
        )
        reranker().rerank("what is the plan", hits(3), 1, surface="turn0")
        engine = Engine(brain, ToolRegistry(), response_retries=2, sleep=lambda _s: None)
        with pytest.raises(ProviderResponseError):
            engine.run([Message.user("hi")])
        brain.close()

    journal = [line for line in lines(caplog) if re.search(LLM_CALL_GATE, line)]
    assert answered.call_count == 3
    assert _noc_columns(journal) == (1, 0)  # one call, and a missing-token ratio of 0
    brain_lines = [line for line in journal if f"provider={VENDOR} " in line]
    assert len(brain_lines) == 3 and all(re.search(NOC_NOT_A_CALL, line) for line in brain_lines)
    assert "model_unavailable: The model is unavailable." in brain_lines[-1]


def test_the_noc_expressions_still_count_a_billed_unreadable_answer():
    """The other shape, on the same expressions: a billed ``fallback`` with its tokens is a call
    with its tokens, and the same line without them is the missing-token count the alert exists
    for. So the replay above reads 0 because the lines changed, not because the columns cannot see
    a ``fallback``."""
    billed = record(
        logging.WARNING,
        "llm end provider=openrouter purpose=main model=z-ai/glm-5.3 duration=3.10s tokens_in=90 "
        "tokens_out=10 tokens_total=100 outcome=fallback reason=invalid_response",
    )
    tokenless = record(
        logging.WARNING,
        "llm end provider=refuseless purpose=main model=kimi-k3.1-pro-abliterated duration=12.94s "
        "outcome=fallback reason=invalid_response",
    )
    assert _noc_columns([billed]) == (1, 0)
    assert _noc_columns([tokenless]) == (1, 1)
