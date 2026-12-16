"""refuseless is a vendor the harness knows, and every call is priced from its live price list.

Issue #844. refuseless.com is an OpenAI-compatible vendor reached through the ``openai`` SDK at its
own host. A completion states tokens and no dollars; the vendor's models list states a ``pricing``
object per model, so the harness reads that list each wake and prices each call from it. There
is deliberately no rate table: a figure the list cannot state is a ``cost unpriced`` gap, never an
estimate.

The wire claims are read off a **real loopback HTTP server** (issue #433's rule); the pricing paths
use respx at the transport, so the real SDK parses every body.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import logging
import re
import threading

import httpx
import pytest
import respx

from basecradle_harness import Message
from basecradle_harness._basecradle import (
    _PROVIDER_BASE_URLS,
    _VENDOR_SURFACES,
    _config_from_env,
    _provider_from_config,
    _require_no_server_builtins,
    _surface_for,
)
from basecradle_harness._describer import (
    DESCRIBER_API_KEY_VAR,
    DESCRIBER_MODEL_VAR,
    DESCRIBER_PROVIDERS_VAR,
    IMAGE_OUTPUT_BUDGET,
    VIDEO_OUTPUT_BUDGET,
    Describer,
    describer_from_env,
)
from basecradle_harness._exceptions import ProviderResponseError
from basecradle_harness._messages import ImageContent
from basecradle_harness._observability import ComputedCost, capture_llm_call, log_llm_call
from basecradle_harness._openai import (
    _AFFINITY,
    CACHE_KEY_FIELD,
    LIST_FALLBACK_MAX_AGE,
    LIST_REREAD_AFTER,
    LIST_REREAD_CAP,
    LIST_REREAD_SLOWDOWN,
    ModelCatalog,
    OpenAIProvider,
)
from basecradle_harness._openai_rates import Usage
from basecradle_harness._refuseless_pricing import Pricing, call_cost, pricing_of
from basecradle_harness._refuseless_pricing import usage_of as listed_usage
from basecradle_harness._resolve import resolve_stems
from basecradle_harness._wake import _cost_report

from ._line_expectations import assert_direct_call
from .conftest import completion, out_message, plain

VENDOR = "refuseless"
HOST = "https://api.refuseless.com/v1"
MODEL = "glm-5.3-flash-abliterated"
OTHER = "deepseek-v4.1-flash-abliterated"
FAKE_KEY = "sk-rl-0123456789abcdef0123456789abcdef"

#: The two `pricing` shapes the vendor serves (read by the capital on 2026-11-09): the plain one,
#: and a discounted one whose top level is the effective price and `regular` the list price.
PLAIN = {"currency": "USD", "input_per_m": 0.12, "cached_input_per_m": 0.025, "output_per_m": 0.5}
DISCOUNTED = {
    "currency": "USD",
    "input_per_m": 0.12,
    "cached_input_per_m": 0.025,
    "output_per_m": 0.45,
    "discounted": True,
    "regular": {"input_per_m": 0.14, "cached_input_per_m": 0.035, "output_per_m": 0.5},
}
USAGE = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}
#: The Responses usage block exactly as the capital read it off a real call (issue #847).
RESPONSES_USAGE = {
    "input_tokens": 39,
    "output_tokens": 10,
    "total_tokens": 49,
    "input_tokens_details": {"cached_tokens": 0},
}


def _row(model: str, pricing: dict | None, *, context: int = 1048576) -> dict:
    row = {
        "id": model,
        "object": "model",
        "created": 0,
        "owned_by": "refuseless",
        "abliterated": True,
        "context_length": context,
        "reasoning_default": "low",
        "reasoning_efforts": ["low", "high", "max"],
        "vision": True,
    }
    if pricing is not None:
        row["pricing"] = pricing
    return row


def _models(*rows: dict) -> dict:
    return {"object": "list", "data": list(rows)}


def _reply(model: str = MODEL, usage: dict | None = None) -> dict:
    body = completion(content="ok")
    body["model"] = model
    body["usage"] = USAGE if usage is None else usage
    return body


def _responses_reply(model: str = MODEL, usage: dict | None = None) -> dict:
    """A Responses body in the vendor's shape (issue #847): only the fields it was read to carry."""
    return {
        "object": "response",
        "id": "resp-0f5c1e9a7d3b4c2e8a61",
        "model": model,
        "status": "completed",
        "output": [out_message("ok")],
        "usage": RESPONSES_USAGE if usage is None else usage,
    }


@pytest.fixture
def refuseless_env(monkeypatch):
    """An agent configured as the issue says the first two will be: the slug and nothing else."""
    monkeypatch.setenv("AI_PROVIDER", VENDOR)
    monkeypatch.setenv("AI_MODEL", MODEL)
    monkeypatch.setenv("AI_API_KEY", FAKE_KEY)
    for var in ("AI_SDK", "AI_SDK_SURFACE", "AI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


@pytest.fixture
def gaps(caplog):
    """The ``cost unpriced`` lines this test's adapter wrote."""
    caplog.set_level(logging.INFO, logger="basecradle_harness")

    def read() -> list[str]:
        return [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("cost unpriced")
        ]

    return read


def _adapter(**kwargs) -> OpenAIProvider:
    return OpenAIProvider(
        MODEL, api_key=FAKE_KEY, base_url=HOST, provider=VENDOR, surface="chat", **kwargs
    )


def _priced(router, models, *, calls: int = 1, reply: dict | None = None) -> list[float | None]:
    """Run `calls` chat turns on one adapter (one wake) and return the ``cost=`` each line carried.

    `models` is what the list read answers: a response, or an exception the transport raises.
    """
    route = router.get(f"{HOST}/models")
    if isinstance(models, Exception):
        route.mock(side_effect=models)
    else:
        route.mock(return_value=models)
    router.post(f"{HOST}/chat/completions").mock(
        return_value=httpx.Response(200, json=reply or _reply())
    )
    handler = _Lines()
    logger = logging.getLogger("basecradle_harness")
    logger.addHandler(handler)
    try:
        adapter = _adapter()
        for _ in range(calls):
            adapter.chat([Message.user("hi")])
        adapter.close()
    finally:
        logger.removeHandler(handler)
    costs = [
        re.search(r" cost=([0-9.]+)", line) for line in handler.lines if line.startswith("llm end ")
    ]
    return [float(found.group(1)) if found else None for found in costs]


class _Lines(logging.Handler):
    """Every line the package writes while installed, as rendered text."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


# --- the vendor is known, with its conventions ----------------------------------------------------


def test_the_slug_alone_configures_the_openai_sdk_on_chat(refuseless_env):
    assert _config_from_env() == (VENDOR, "openai", "chat")


def test_the_build_aims_the_openai_sdk_at_the_vendors_own_host(refuseless_env):
    provider = _provider_from_config(*_config_from_env())
    assert isinstance(provider, OpenAIProvider)
    assert provider.provider == VENDOR
    assert provider.surface == "chat"
    assert provider.base_url == HOST == _PROVIDER_BASE_URLS[VENDOR]
    assert provider._affinity is None
    provider.close()


def test_ai_base_url_still_overrides_the_default_host(refuseless_env):
    refuseless_env.setenv("AI_BASE_URL", "https://eu.refuseless.example/v1")
    provider = _provider_from_config(*_config_from_env())
    assert provider.base_url == "https://eu.refuseless.example/v1"
    provider.close()


@pytest.mark.parametrize("surface", ["chat", "responses"])
def test_both_affinity_cells_are_a_decided_no(surface):
    assert (VENDOR, surface) in _AFFINITY
    assert _AFFINITY[(VENDOR, surface)] is None


def test_responses_is_accepted_because_the_vendor_serves_it(refuseless_env):
    """Issue #847: the vendor's own unknown-endpoint error lists ``POST /v1/responses``."""
    refuseless_env.setenv("AI_SDK_SURFACE", "responses")
    assert _config_from_env() == (VENDOR, "openai", "responses")
    provider = _provider_from_config(*_config_from_env())
    assert provider.surface == "responses"
    assert provider.base_url == HOST
    assert provider._affinity is None
    provider.close()


def test_every_reader_of_a_surface_reads_the_same_cell():
    """The describer's own stack and the off-box resolver share `_surface_for`'s rule."""
    assert _surface_for("openai", None, VENDOR) == "chat"
    assert _surface_for("openai", "chat", VENDOR) == "chat"
    assert _surface_for("openai", "responses", VENDOR) == "responses"
    assert resolve_stems(provider=VENDOR)["ai_sdk_surface"] == "chat"
    resolved = resolve_stems(provider=VENDOR, surface="responses")
    assert resolved["ai_sdk_surface"] == "responses"
    assert resolved["builtins"] == []


def test_a_vendor_that_narrows_its_surfaces_is_still_refused_in_one_place(monkeypatch):
    """refuseless no longer narrows, so the refusal is kept honest with a vendor that does."""
    monkeypatch.setitem(_VENDOR_SURFACES, VENDOR, (("chat",), "chat"))
    assert _surface_for("openai", None, VENDOR) == "chat"
    with pytest.raises(ValueError, match=r"'refuseless' documents only the \('chat',\) surface"):
        _surface_for("openai", "responses", VENDOR)
    with pytest.raises(ValueError, match="documents only"):
        resolve_stems(provider=VENDOR, surface="responses")


def test_a_server_side_built_in_is_refused_on_responses_too(refuseless_env):
    with pytest.raises(ValueError, match="'refuseless' runs no server-side built-in"):
        _provider_from_config(VENDOR, "openai", "responses", builtins=["web_search"])


@pytest.mark.parametrize("sdk", ["xai-sdk", "openrouter", "google-genai", "anthropic"])
def test_a_native_sdk_cannot_reach_it(refuseless_env, sdk):
    with pytest.raises(ValueError, match="requires AI_PROVIDER"):
        _provider_from_config(VENDOR, sdk, "", model=MODEL, api_key=FAKE_KEY)


def test_a_server_side_built_in_is_refused_rather_than_silently_dropped(refuseless_env):
    with pytest.raises(ValueError, match="'refuseless' runs no server-side built-in"):
        _provider_from_config(VENDOR, "openai", "chat", builtins=["web_search"])
    with pytest.raises(ValueError, match="runs no server-side built-in"):
        _require_no_server_builtins(VENDOR, ["web_search"])
    _require_no_server_builtins(VENDOR, [])


def test_a_misspelled_slug_is_still_a_generic_vendor_that_needs_a_host(refuseless_env):
    refuseless_env.setenv("AI_PROVIDER", "refuselss")
    with pytest.raises(ValueError, match=r"AI_PROVIDER='refuselss'.*set AI_BASE_URL"):
        _config_from_env()


def test_resolved_config_reports_a_live_computed_basis_and_claims_no_row(refuseless_env):
    report = _cost_report(VENDOR, "openai", MODEL)
    assert report == {
        "cost_basis": "computed",
        "cost_rates_source": f"GET {HOST}/models → data[].pricing, read live by each wake",
        "cost_model_priced": None,
    }
    refuseless_env.setenv("AI_BASE_URL", "https://eu.refuseless.example/v1/")
    source = _cost_report(VENDOR, "openai", MODEL)["cost_rates_source"]
    assert source.startswith("GET https://eu.refuseless.example/v1/models ")


# --- the pricing arithmetic -----------------------------------------------------------------------


def test_the_plain_shape_prices_tokens_at_the_top_level_rates():
    # 1,000 × $0.12/M + 200 × $0.50/M
    cost = call_cost(pricing_of(_row(MODEL, PLAIN)), Usage(input=1000, cached=0, output=200))
    assert isinstance(cost, ComputedCost)
    assert cost == pytest.approx(0.00022)


def test_the_discounted_shape_prices_at_the_effective_rate_never_the_list_price():
    # 1,000 × $0.12/M + 200 × $0.45/M; `regular` ($0.14 / $0.50) is never read.
    cost = call_cost(pricing_of(_row(MODEL, DISCOUNTED)), Usage(input=1000, cached=0, output=200))
    assert cost == pytest.approx(0.00021)


def test_a_stated_cached_count_is_priced_at_the_cached_rate():
    # 600 uncached × $0.12/M + 400 cached × $0.025/M + 200 × $0.50/M
    cost = call_cost(pricing_of(_row(MODEL, PLAIN)), Usage(input=1000, cached=400, output=200))
    assert cost == pytest.approx((600 * 0.12 + 400 * 0.025 + 200 * 0.5) / 1e6)


def test_a_rate_the_call_does_not_need_is_not_required():
    pricing = Pricing(input=0.12, output=0.5)
    assert call_cost(pricing, Usage(input=10, cached=0, output=1)) == pytest.approx(0.0000017)
    assert call_cost(pricing, Usage(input=10, cached=4, output=1)) is None


def test_a_cache_write_has_no_published_rate_so_the_call_is_unpriced():
    pricing = pricing_of(_row(MODEL, PLAIN))
    assert call_cost(pricing, Usage(input=1000, cached=0, output=200, cache_write=10)) is None


def test_a_call_with_no_counts_is_unpriced():
    assert call_cost(pricing_of(_row(MODEL, PLAIN)), None) is None


@pytest.mark.parametrize(
    "pricing",
    [
        None,
        {**PLAIN, "currency": "EUR"},
        {key: value for key, value in PLAIN.items() if key != "currency"},
        {key: value for key, value in PLAIN.items() if key != "input_per_m"},
        {key: value for key, value in PLAIN.items() if key != "output_per_m"},
        {**PLAIN, "input_per_m": "0.12"},
        {**PLAIN, "output_per_m": True},
        {**PLAIN, "output_per_m": -0.5},
        {**PLAIN, "input_per_m": float("nan")},
        {**PLAIN, "input_per_m": float("inf")},
        "0.12",
    ],
)
def test_a_row_that_states_no_usable_dollar_price_has_none(pricing):
    row = _row(MODEL, None)
    if pricing is not None:
        row["pricing"] = pricing
    assert pricing_of(row) is None


def test_a_malformed_cached_rate_reads_as_absent_not_as_a_broken_row():
    pricing = pricing_of(_row(MODEL, {**PLAIN, "cached_input_per_m": "cheap"}))
    assert pricing == Pricing(input=0.12, output=0.5, cached_input=None)


# --- the adapter: one read per wake, every gap stated once ----------------------------------------


def test_a_call_is_priced_from_the_list_and_the_line_says_computed(caplog):
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            return_value=httpx.Response(200, json=_models(_row(MODEL, DISCOUNTED)))
        )
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        adapter = _adapter()
        adapter.chat([Message.user("hi")])
        adapter.chat([Message.user("again")])
        adapter.close()
    assert models.call_count == 1
    assert models.calls[0].request.headers["authorization"] == f"Bearer {FAKE_KEY}"
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("llm end ")]
    assert len(lines) == 2
    for line in lines:
        assert "provider=refuseless" in line
        assert f"model={MODEL}" in line
        assert "tokens_in=1000 tokens_out=200" in line
        assert "cost=0.00021" in line
        assert "cost_basis=computed" in line
    assert not [r for r in caplog.records if r.getMessage().startswith("cost unpriced")]


def test_the_model_the_response_names_is_the_row_that_prices_it(gaps):
    with respx.mock(assert_all_mocked=True) as router:
        listed = _models(_row(MODEL, PLAIN), _row(OTHER, DISCOUNTED))
        (cost,) = _priced(router, httpx.Response(200, json=listed), reply=_reply(model=OTHER))
    assert cost == pytest.approx(0.00021)
    assert not gaps()


@pytest.mark.parametrize(
    "models",
    [
        httpx.Response(503, json={"error": {"message": "unavailable"}}),
        httpx.Response(401, json={"error": {"message": "bad key"}}),
        # A 200 that is not the list: an edge page answering in place of the API.
        httpx.Response(200, text="<!DOCTYPE html><title>Attention Required!</title>"),
    ],
    ids=["server_error", "refused", "not_json"],
)
def test_an_unreadable_list_is_one_rates_unavailable_gap_and_one_request(gaps, models):
    with respx.mock(assert_all_mocked=True) as router:
        costs = _priced(router, models, calls=3)
        assert router.routes[0].call_count == 1
    assert costs == [None, None, None]
    assert gaps() == [
        f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=rates_unavailable"
    ]


def test_an_unreachable_list_is_a_gap_too(gaps):
    with respx.mock(assert_all_mocked=True) as router:
        costs = _priced(router, httpx.ConnectError("refused"), calls=2)
    assert costs == [None, None]
    assert gaps() == [
        f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=rates_unavailable"
    ]


def test_a_model_the_list_has_no_row_for_is_unknown(gaps):
    with respx.mock(assert_all_mocked=True) as router:
        costs = _priced(router, httpx.Response(200, json=_models(_row(OTHER, PLAIN))), calls=2)
    assert costs == [None, None]
    assert gaps() == [
        f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=unknown_model"
    ]


@pytest.mark.parametrize("pricing", [None, {**PLAIN, "currency": "EUR"}])
def test_a_row_with_no_usable_price_is_not_reported(gaps, pricing):
    with respx.mock(assert_all_mocked=True) as router:
        (cost,) = _priced(router, httpx.Response(200, json=_models(_row(MODEL, pricing))))
    assert cost is None
    assert gaps() == [
        f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=not_reported"
    ]


def test_the_context_limit_comes_from_the_same_one_read(gaps):
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            return_value=httpx.Response(200, json=_models(_row(MODEL, PLAIN, context=524288)))
        )
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        adapter = _adapter()
        assert adapter.context_limit() == 524288
        adapter.chat([Message.user("hi")])
        adapter.close()
    assert models.call_count == 1
    assert not gaps()


def test_an_unreadable_list_leaves_the_context_limit_to_its_floor(caplog):
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(500, json={}))
        adapter = _adapter()
        assert adapter.context_limit() is None
        assert adapter.context_limit() is None
        adapter.close()
        assert router.routes[0].call_count == 1
    (warning,) = [r for r in caplog.records if "Could not read the model list" in r.getMessage()]
    assert HOST in warning.getMessage()


def test_no_other_vendor_reads_the_list_on_a_call():
    """The list read is refuseless's: a generic vendor's call sends nothing but the call."""
    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://api.wiro.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        adapter = OpenAIProvider(
            MODEL,
            api_key=FAKE_KEY,
            base_url="https://api.wiro.example/v1",
            provider="wiro",
            surface="chat",
        )
        adapter.chat([Message.user("hi")])
        adapter.close()
        assert len(router.calls) == 1


# --- the bytes on the wire ------------------------------------------------------------------------


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


@contextlib.contextmanager
def _vendor():
    """A fake refuseless on loopback: its models list and both call surfaces, recording each request."""
    seen: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self, body: dict) -> None:
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _record(self, body) -> None:
            seen.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )

        def do_GET(self):
            self._record(None)
            self._answer(_models(_row(MODEL, PLAIN)))

        def do_POST(self):
            self._record(json.loads(self.rfile.read(int(self.headers.get("content-length") or 0))))
            self._answer(_responses_reply() if self.path.endswith("/responses") else _reply())

        def log_message(self, *args):
            pass

    server = _Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", seen
    finally:
        server.shutdown()
        server.server_close()


def test_a_wake_sends_the_call_and_one_list_read_with_the_agents_key_and_nothing_else(
    refuseless_env, caplog
):
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    with _vendor() as (root, seen):
        refuseless_env.setenv("AI_BASE_URL", root)
        provider = _provider_from_config(*_config_from_env(), default_output_tokens=32768)
        provider.bind_conversation("timeline:019f6e71-2a12-7b69-a204-0fec1497b9c2")
        provider.chat([Message.user("hi")])
        provider.chat([Message.user("again")])
        provider.close()
    reads = [r for r in seen if r["method"] == "GET"]
    calls = [r for r in seen if r["method"] == "POST"]
    assert [r["path"] for r in reads] == ["/v1/models"]
    assert [r["path"] for r in calls] == ["/v1/chat/completions"] * 2
    for request in seen:
        assert request["headers"]["authorization"] == f"Bearer {FAKE_KEY}"
        assert "x-grok-conv-id" not in request["headers"]
        assert "x-openrouter-metadata" not in request["headers"]
    for call in calls:
        body = call["body"]
        assert body["model"] == MODEL
        assert body["max_tokens"] == 32768
        for field in (CACHE_KEY_FIELD, "search_parameters", "provider", "tools"):
            assert field not in body
    llm = [r.getMessage() for r in caplog.records if r.getMessage().startswith("llm end ")]
    assert all("cost=0.00022" in line and "cost_basis=computed" in line for line in llm)
    # The contract's shape of each line, which the live gate reads the vendor's own with (#904).
    for line in llm:
        assert_direct_call(line, provider=VENDOR, model=MODEL, cost="computed")


def test_a_responses_wake_sends_the_responses_call_and_nothing_vendor_specific(
    refuseless_env, caplog
):
    """Issue #847, read off a real loopback server: the cell sends what the vendor documents."""
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    with _vendor() as (root, seen):
        refuseless_env.setenv("AI_BASE_URL", root)
        refuseless_env.setenv("AI_SDK_SURFACE", "responses")
        provider = _provider_from_config(*_config_from_env(), default_output_tokens=32768)
        provider.bind_conversation("timeline:019f6e71-2a12-7b69-a204-0fec1497b9c2")
        assert provider.chat([Message.user("hi")]).content == "ok"
        assert provider.chat([Message.user("again")]).content == "ok"
        provider.close()
    reads = [r for r in seen if r["method"] == "GET"]
    calls = [r for r in seen if r["method"] == "POST"]
    assert [r["path"] for r in reads] == ["/v1/models"]
    assert [r["path"] for r in calls] == ["/v1/responses"] * 2
    for request in seen:
        assert request["headers"]["authorization"] == f"Bearer {FAKE_KEY}"
        assert "x-grok-conv-id" not in request["headers"]
        assert "x-openrouter-metadata" not in request["headers"]
    for call in calls:
        body = call["body"]
        assert body["model"] == MODEL
        assert body["max_output_tokens"] == 32768
        assert body["input"]
        # The endpoint is stateless and runs no server tool: no routing key, no stored state.
        for field in (
            CACHE_KEY_FIELD,
            "previous_response_id",
            "store",
            "search_parameters",
            "provider",
            "tools",
            "max_tokens",
        ):
            assert field not in body
    llm = [r.getMessage() for r in caplog.records if r.getMessage().startswith("llm end ")]
    assert len(llm) == 2
    assert all("cost=0.00000968" in line and "cost_basis=computed" in line for line in llm)
    for line in llm:
        assert_direct_call(line, provider=VENDOR, model=MODEL, cost="computed")


# --- one list per credential per wake, however many adapters read it -----------------------------


@pytest.mark.parametrize(
    "usage",
    [
        {"completion_tokens": 200},
        {"prompt_tokens": 1000},
        {"prompt_tokens": True, "completion_tokens": 200},
        {"prompt_tokens": 1000, "completion_tokens": -1},
        {"prompt_tokens": "1000", "completion_tokens": 200},
        None,
    ],
)
def test_a_usage_block_missing_either_count_prices_nothing_rather_than_low(usage):
    """A missing prompt count read as zero would log a small, wrong dollar the dashboard sums."""
    assert listed_usage(usage) is None


def test_a_usage_block_with_both_counts_reads_its_cache_details():
    usage = {**USAGE, "prompt_tokens_details": {"cached_tokens": 400}}
    assert listed_usage(usage) == Usage(input=1000, cached=400, output=200)


def test_a_responses_usage_block_reads_in_its_own_spelling():
    """Issue #847: the Responses surface states ``input_tokens`` and a cached split."""
    assert listed_usage(RESPONSES_USAGE) == Usage(input=39, cached=0, output=10)
    cached = {**RESPONSES_USAGE, "input_tokens_details": {"cached_tokens": 24}}
    assert listed_usage(cached) == Usage(input=39, cached=24, output=10)


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": 39},
        {"output_tokens": 10},
        {"input_tokens": 39, "output_tokens": None},
        {"input_tokens": False, "output_tokens": 10},
        # One count from each spelling is not one call's usage.
        {"prompt_tokens": 39, "output_tokens": 10},
        {"input_tokens": 39, "completion_tokens": 10},
    ],
)
def test_a_responses_block_missing_either_count_prices_nothing(usage):
    assert listed_usage(usage) is None


@pytest.mark.parametrize(
    "details",
    [
        {"cached_tokens": "24"},
        {"cached_tokens": True},
        {"cached_tokens": -1},
        {"cache_write_tokens": 2.5},
        "24",
        [24],
    ],
)
def test_a_present_but_unreadable_detail_prices_nothing_rather_than_an_estimate(details):
    """Read as zero, a cached count would be priced at the full rate, a cache write ignored."""
    assert listed_usage({**RESPONSES_USAGE, "input_tokens_details": details}) is None
    assert listed_usage({**USAGE, "prompt_tokens_details": details}) is None


def test_an_absent_or_null_detail_is_zero():
    assert listed_usage({**RESPONSES_USAGE, "input_tokens_details": None}) == Usage(39, 0, 10)
    assert listed_usage({**RESPONSES_USAGE, "input_tokens_details": {"cached_tokens": None}}) == (
        Usage(input=39, cached=0, output=10)
    )
    assert listed_usage(USAGE) == Usage(input=1000, cached=0, output=200)


def test_a_spelling_reads_only_its_own_details():
    """A cached count in the other spelling's details is not this spelling's."""
    usage = {**RESPONSES_USAGE, "prompt_tokens_details": {"cached_tokens": 24}}
    usage["input_tokens_details"] = {}
    assert listed_usage(usage) == Usage(input=39, cached=0, output=10)


def _priced_responses(usage: dict, pricing: dict = PLAIN) -> tuple[list[str], list[str]]:
    """One Responses call on a refuseless adapter: its ``llm`` lines and its ``cost unpriced`` lines."""
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(
            return_value=httpx.Response(200, json=_models(_row(MODEL, pricing)))
        )
        call = router.post(f"{HOST}/responses").mock(
            return_value=httpx.Response(200, json=_responses_reply(usage=usage))
        )
        handler = _Lines()
        logger = logging.getLogger("basecradle_harness")
        level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            adapter = OpenAIProvider(
                MODEL, api_key=FAKE_KEY, base_url=HOST, provider=VENDOR, surface="responses"
            )
            assert adapter.chat([Message.user("hi")]).content == "ok"
            adapter.close()
        finally:
            logger.setLevel(level)
            logger.removeHandler(handler)
        assert call.call_count == 1
    llm = [line for line in handler.lines if line.startswith("llm end ")]
    gaps = [line for line in handler.lines if line.startswith("cost unpriced")]
    return llm, gaps


def test_a_responses_call_with_nothing_cached_is_priced_at_the_input_rate():
    (line,), gaps = _priced_responses(RESPONSES_USAGE)
    # 39 × $0.12/M + 10 × $0.50/M
    assert re.search(r" cost=([0-9.]+)", line).group(1) == "0.00000968"
    assert "cost_basis=computed" in line
    assert "tokens_in=39 tokens_out=10" in line
    assert not gaps


def test_a_responses_call_prices_its_cached_tokens_at_the_cached_rate():
    usage = {**RESPONSES_USAGE, "input_tokens_details": {"cached_tokens": 24}}
    (line,), gaps = _priced_responses(usage)
    # (39 − 24) × $0.12/M + 24 × $0.025/M + 10 × $0.50/M
    expected = (15 * 0.12 + 24 * 0.025 + 10 * 0.5) / 1e6
    assert float(re.search(r" cost=([0-9.]+)", line).group(1)) == pytest.approx(expected, rel=1e-6)
    assert "cached_tokens=24" in line
    assert not gaps


def test_a_cached_responses_call_on_a_row_with_no_cached_rate_is_not_reported():
    usage = {**RESPONSES_USAGE, "input_tokens_details": {"cached_tokens": 24}}
    pricing = {key: value for key, value in PLAIN.items() if key != "cached_input_per_m"}
    (line,), gaps = _priced_responses(usage, pricing)
    assert " cost=" not in line
    assert gaps == [
        f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=not_reported"
    ]


def test_a_missing_count_on_the_wire_is_a_not_reported_gap(gaps):
    with respx.mock(assert_all_mocked=True) as router:
        listed = httpx.Response(200, json=_models(_row(MODEL, PLAIN)))
        (cost,) = _priced(router, listed, reply=_reply(usage={"completion_tokens": 200}))
    assert cost is None
    assert gaps() == [
        f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=not_reported"
    ]


def test_adapters_handed_one_catalog_read_the_list_once_and_state_a_gap_once(refuseless_env, gaps):
    catalog = ModelCatalog()
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(return_value=httpx.Response(503, json={}))
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        for budget in (2048, 6144, 4096):
            adapter = _provider_from_config(
                *_config_from_env(), max_output_tokens=budget, catalog=catalog
            )
            adapter.chat([Message.user("hi")])
            adapter.close()
    assert models.call_count == 1
    assert len(gaps()) == 1


def test_a_refuseless_describer_reads_the_list_once_across_its_budgets(refuseless_env, gaps):
    """The describer builds one adapter per output budget (issue #488); they share one list."""
    refuseless_env.setenv(DESCRIBER_MODEL_VAR, MODEL)
    refuseless_env.setenv(DESCRIBER_API_KEY_VAR, "sk-rl-describer-0123456789abcdef01234567")
    refuseless_env.setenv(DESCRIBER_PROVIDERS_VAR, "refuseless")
    describer = describer_from_env()
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(return_value=httpx.Response(503, json={}))
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        for budget in (IMAGE_OUTPUT_BUDGET, VIDEO_OUTPUT_BUDGET):
            describer._provider_for(budget).chat([Message.user("describe")])
    assert models.call_count == 1
    assert (
        models.calls[0]
        .request.headers["authorization"]
        .endswith("describer-0123456789abcdef01234567")
    )
    assert len(gaps()) == 1


# --- a price list that could not be read is read again, never held unread (issue #874) -----------
#
# On 2026-11-11 two refuseless agents logged 46 answered, billed calls with no `cost=`. The list was
# read once per adapter and a failed read was held for the adapter's whole life, so one blip at the
# moment of that read unpriced every call the wake went on to make, calls that were themselves
# answered (the model call is retried; the list read was not).


class _Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


LIST = _models(_row(MODEL, PLAIN))
OTHER_KEY = "sk-rl-fedcba9876543210fedcba9876543210"
OTHER_HOST = "https://eu.api.refuseless.com/v1"
GAP = f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=rates_unavailable"


def _wake(router, clock: _Clock, *, at: list[float], key: str = FAKE_KEY) -> list[str]:
    """One adapter (one wake) making a call at each moment in `at`; the ``llm`` lines it wrote."""
    router.post(f"{HOST}/chat/completions").mock(return_value=httpx.Response(200, json=_reply()))
    handler = _Lines()
    logger = logging.getLogger("basecradle_harness")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        adapter = OpenAIProvider(
            MODEL,
            api_key=key,
            base_url=HOST,
            provider=VENDOR,
            surface="chat",
            catalog=ModelCatalog(clock=clock),
        )
        for moment in at:
            clock.now = moment
            adapter.chat([Message.user("hi")])
        adapter.close()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    return [plain(line) for line in handler.lines if line.startswith("llm end ")]


def _cost_of(line: str) -> float | None:
    found = re.search(r" cost=([0-9.]+)", line)
    return float(found.group(1)) if found else None


def test_a_failed_read_is_read_again_and_the_calls_after_it_are_priced(gaps, caplog):
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(503, json={}), httpx.Response(200, json=LIST)]
        )
        start = clock.now
        lines = _wake(router, clock, at=[start, start + 1, start + LIST_REREAD_AFTER, start + 9])
    # The second call is inside the wait, so it sends no read; the third reads, and is priced.
    assert models.call_count == 2
    assert [_cost_of(line) for line in lines] == [None, None, 0.00022, 0.00022]
    assert gaps() == [GAP]
    assert any(
        r.getMessage() == f"Read the model list from {HOST}, so calls are priced again"
        for r in caplog.records
    )


def test_every_call_made_while_no_list_was_read_says_so_on_its_own_line(gaps):
    """The never-priced case is counted per call, not inferred from one line per wake."""
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(503, json={}))
        lines = _wake(router, clock, at=[clock.now, clock.now + 1, clock.now + 2])
    assert len(lines) == 3
    for line in lines:
        assert _cost_of(line) is None
        assert "cost_basis" not in line
        # Where the cost would stand, so no column the NOC already reads moves.
        assert "cached_tokens" not in line
        assert "tokens_total=1200 cost_gap=rates_unavailable outcome=ok" in line
    assert gaps() == [GAP]


def test_a_priced_call_carries_no_gap():
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(200, json=LIST))
        (line,) = _wake(router, clock, at=[clock.now])
    assert _cost_of(line) == pytest.approx(0.00022)
    assert "cost_gap" not in line


# Issue #876. A list read that **answered** was held for the wake whatever it said, and a gap in the
# row it held (no price for the model, no row at all) was one WARNING per wake and nothing on any
# call's line: on 2026-11-11 a wake across a vendor gateway outage logged 27 of 27 answered,
# billed calls with no `cost=` and no line saying so, while another had 1 of 7, and the two read
# alike. Every gap is now counted on its own line, and a row that could not price a call is read
# again, the lesson #874 applied to a read that answered.

#: A row the vendor serves with no usable price: the shape a list read during the outage can hold.
UNPRICED_LIST = _models(_row(MODEL, None))
NOT_REPORTED_GAP = (
    f"cost unpriced provider=refuseless model={MODEL} charge=tokens reason=not_reported"
)


@pytest.mark.parametrize(
    ("listed", "gap"),
    [(UNPRICED_LIST, "not_reported"), (_models(_row(OTHER, PLAIN)), "unknown_model")],
    ids=["no_price_on_the_row", "no_row"],
)
def test_a_list_that_could_not_price_a_call_is_read_again(gaps, listed, gap):
    """The 27-of-27 wake: the list answered with nothing to price the model by, and was held."""
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(200, json=listed), httpx.Response(200, json=LIST)]
        )
        start = clock.now
        lines = _wake(router, clock, at=[start, start + 1, start + LIST_REREAD_AFTER, start + 9])
        # The second call is inside the wait, so it sends no read; the third reads, and is priced.
        assert models.call_count == 2
    assert [_cost_of(line) for line in lines] == [None, None, 0.00022, 0.00022]
    assert [f"cost_gap={gap} " in line for line in lines] == [True, True, False, False]
    assert len(gaps()) == 1


@pytest.mark.parametrize(
    ("listed", "gap"),
    [(UNPRICED_LIST, "not_reported"), (_models(_row(OTHER, PLAIN)), "unknown_model")],
    ids=["no_price_on_the_row", "no_row"],
)
def test_every_call_the_list_cannot_price_says_so_on_its_own_line(gaps, listed, gap):
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(200, json=listed))
        lines = _wake(router, clock, at=[clock.now, clock.now + 1, clock.now + 2])
    assert len(lines) == 3
    for line in lines:
        assert _cost_of(line) is None
        assert "cost_basis" not in line
        assert f"tokens_total=1200 cost_gap={gap} outcome=ok" in line
    assert len(gaps()) == 1


def test_a_row_that_never_states_a_price_is_read_again_on_the_failed_reads_backoff():
    """A model the vendor lists without a price costs a read per backoff, never one per call."""
    clock = _Clock()
    catalog = ModelCatalog(clock=clock)
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            return_value=httpx.Response(200, json=UNPRICED_LIST)
        )
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        adapter = _adapter(catalog=catalog)
        waits = []
        for _ in range(9):
            adapter.chat([Message.user("hi")])
            reads = models.call_count
            wait = catalog._next_read - clock.now
            # A call an instant before the wait is over sends no read; one at the wait reads again.
            clock.now += wait - 0.001
            adapter.chat([Message.user("hi")])
            assert models.call_count == reads
            clock.now += 0.001
            waits.append(wait)
        adapter.close()
    assert waits[:4] == [LIST_REREAD_AFTER * 2**n for n in range(4)]
    assert waits[-1] == LIST_REREAD_CAP


def test_a_reread_that_fails_keeps_the_list_that_answered(gaps, caplog):
    """Re-asking never makes a call worse off: the held list still prices what it priced."""
    clock = _Clock()
    other_reply = _reply(model=OTHER)
    listed = _models(_row(OTHER, PLAIN), _row(MODEL, None, context=524288))
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(200, json=listed), httpx.Response(503, json={})]
        )
        router.post(f"{HOST}/chat/completions").mock(
            side_effect=[
                httpx.Response(200, json=_reply()),
                httpx.Response(200, json=other_reply),
                httpx.Response(200, json=_reply()),
            ]
        )
        adapter = _adapter(catalog=ModelCatalog(clock=clock))
        with capture_llm_call() as first:
            adapter.chat([Message.user("hi")])
        clock.now += LIST_REREAD_AFTER
        # The re-read fails: the row it held still prices the other model, and the context limit
        # still comes from it.
        with capture_llm_call() as second:
            adapter.chat([Message.user("hi")])
        with capture_llm_call() as third:
            adapter.chat([Message.user("hi")])
        assert adapter.context_limit() == 524288
        adapter.close()
        assert models.call_count == 2
    assert (first.cost, first.cost_gap) == (None, "not_reported")
    assert second.cost == pytest.approx(0.00022)
    assert (third.cost, third.cost_gap) == (None, "not_reported")
    # Never `rates_unavailable`: a list was read, and nothing warns that one could not be.
    assert gaps() == [NOT_REPORTED_GAP]
    assert not [r for r in caplog.records if "Could not read the model list" in r.getMessage()]


def test_a_reread_inside_an_outage_never_takes_a_price_away(gaps):
    """A re-read asked for one model's gap lands in an outage and answers with no prices: the model
    the held list priced is still priced, and the gap's model is priced once a read states it."""
    clock = _Clock()
    held = _models(_row(MODEL, PLAIN), _row(OTHER, None))
    degraded = _models(_row(MODEL, None), _row(OTHER, None))
    healed = _models(_row(MODEL, None), _row(OTHER, PLAIN))
    # (moment, the model the response names): OTHER's gap asks for a re-read at +5 s, which answers
    # degraded; OTHER's next gap asks again (due 10 s later, the doubled backoff), which heals it.
    steps = [(0, OTHER), (5, MODEL), (20, OTHER), (30, OTHER), (31, MODEL)]
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(200, json=body) for body in (held, degraded, healed)]
        )
        router.post(f"{HOST}/chat/completions").mock(
            side_effect=[httpx.Response(200, json=_reply(model=model)) for _, model in steps]
        )
        adapter = _adapter(catalog=ModelCatalog(clock=clock))
        calls = []
        for moment, _ in steps:
            clock.now = 1000.0 + moment
            with capture_llm_call() as call:
                adapter.chat([Message.user("hi")])
            calls.append(call)
        adapter.close()
        assert models.call_count == 3
    assert [call.cost_gap for call in calls] == ["not_reported", None, "not_reported", None, None]
    # MODEL stays priced through the degraded read and the healed one, which both state no price
    # for it; OTHER is priced from the read that states one.
    assert [calls[i].cost for i in (1, 3, 4)] == [pytest.approx(0.00022)] * 3


def test_a_reread_waits_at_least_four_times_as_long_as_the_last_read_took():
    """The re-read of a slow list that answered keeps reads under a fifth of the wake, as #874's
    failed read does: the doubling alone (5, 10, 20 s) is shorter than a read near its timeout."""
    clock = _Clock()
    catalog = ModelCatalog(clock=clock)

    def slow(request):
        clock.now += 40.0
        return httpx.Response(200, json=UNPRICED_LIST)

    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(side_effect=slow)
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        adapter = _adapter(catalog=catalog)
        adapter.chat([Message.user("hi")])
        adapter.close()
    assert catalog._next_read - clock.now == LIST_REREAD_SLOWDOWN * 40.0


@pytest.mark.parametrize(
    "usage",
    [
        {"completion_tokens": 200},
        {**USAGE, "prompt_tokens_details": {"cache_write_tokens": 10}},
        {**USAGE, "prompt_tokens_details": {"cache_write_tokens": -1}},
    ],
    ids=["a_count_missing", "a_cache_write", "an_unreadable_detail"],
)
def test_a_gap_in_the_calls_own_usage_is_counted_and_never_reread(gaps, usage):
    """No list can price what the call did not state, so asking the vendor's list again is waste."""
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(return_value=httpx.Response(200, json=LIST))
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply(usage=usage))
        )
        adapter = _adapter(catalog=ModelCatalog(clock=clock))
        calls = []
        for _ in range(3):
            with capture_llm_call() as call:
                adapter.chat([Message.user("hi")])
            calls.append(call)
            clock.now += LIST_REREAD_CAP
        adapter.close()
        assert models.call_count == 1
    assert [(call.cost, call.cost_gap) for call in calls] == [(None, "not_reported")] * 3
    assert gaps() == [NOT_REPORTED_GAP]


def test_the_wake_across_the_outage_reads_as_what_it_was(gaps, caplog):
    """Wake B of issue #876, call by call: a usage-less unreadable attempt, then answered calls
    priced from a list that answered without a price for the model.

    The unreadable attempt reported no usage, so it states no gap. Before, its ``not_reported``
    WARNING was written first, and being once per wake it stood for the answered calls' real gap
    too, with nothing on their lines: 23 unpriced calls read alike to one. Now each answered call
    says so, and the list is read again until it prices them. And since issue #1029 a body with no
    answer in it and no bill is no call at all: it writes no billed line (the engine's decision
    line is its only one), where it was once a tokenless ``fallback`` the fleet counted.
    """
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    clock = _Clock()
    unreadable = {**completion(content="ok"), "choices": [], "model": MODEL}
    unreadable.pop("usage", None)
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(200, json=UNPRICED_LIST), httpx.Response(200, json=LIST)]
        )
        router.post(f"{HOST}/chat/completions").mock(
            side_effect=[httpx.Response(200, json=unreadable)]
            + [httpx.Response(200, json=_reply())] * 3
        )
        adapter = _adapter(catalog=ModelCatalog(clock=clock))
        # The engine would retry it; the attempt's own billed line is what is under test here.
        with pytest.raises(ProviderResponseError):
            adapter.chat([Message.user("hi")])
        assert not gaps()
        for moment in (1, 2, LIST_REREAD_AFTER + 1):
            clock.now = 1000.0 + moment
            adapter.chat([Message.user("hi")])
        adapter.close()
        assert models.call_count == 2
    llm = [plain(r.getMessage()) for r in caplog.records if r.getMessage().startswith("llm end ")]
    lines = llm
    assert not any("outcome=fallback" in line for line in lines)
    assert [_cost_of(line) for line in lines] == [None, None, 0.00022]
    assert [" cost_gap=not_reported " in line for line in lines] == [True, True, False]
    assert gaps() == [NOT_REPORTED_GAP]
    assert any(
        r.getMessage() == f"Read the model list from {HOST} again, after it could not price a call"
        for r in caplog.records
    )


def test_one_cached_call_on_a_row_with_no_cached_rate_is_the_one_line_that_says_so(gaps):
    """The 1-of-7 shape: the calls that cached nothing are priced, and the one that cached is
    counted on its own line rather than hidden behind a WARNING that reads like the whole wake's."""
    clock = _Clock()
    uncached = {key: value for key, value in PLAIN.items() if key != "cached_input_per_m"}
    cached = {**RESPONSES_USAGE, "input_tokens_details": {"cached_tokens": 24}}
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[
                httpx.Response(200, json=_models(_row(MODEL, uncached))),
                httpx.Response(200, json=LIST),
            ]
        )
        router.post(f"{HOST}/responses").mock(
            side_effect=[
                httpx.Response(200, json=_responses_reply()),
                httpx.Response(200, json=_responses_reply(usage=cached)),
                httpx.Response(200, json=_responses_reply()),
                httpx.Response(200, json=_responses_reply(usage=cached)),
            ]
        )
        adapter = OpenAIProvider(
            MODEL,
            api_key=FAKE_KEY,
            base_url=HOST,
            provider=VENDOR,
            surface="responses",
            catalog=ModelCatalog(clock=clock),
        )
        calls = []
        for moment in (0, 1, 2, LIST_REREAD_AFTER + 1):
            clock.now = 1000.0 + moment
            with capture_llm_call() as call:
                adapter.chat([Message.user("hi")])
            calls.append(call)
        adapter.close()
        # The row lacked the rate the cached call needed, so the list was read again, and the
        # read that stated it priced the next cached call.
        assert models.call_count == 2
    assert [call.cost_gap for call in calls] == [None, "not_reported", None, None]
    assert [call.cost is None for call in calls] == [False, True, False, False]
    assert gaps() == [NOT_REPORTED_GAP]


def test_the_wait_between_reads_doubles_up_to_its_cap():
    clock = _Clock()
    catalog = ModelCatalog(clock=clock)
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(return_value=httpx.Response(503, json={}))
        adapter = _adapter(catalog=catalog)
        waits = []
        for _ in range(9):
            reads = models.call_count
            adapter.context_limit()
            assert models.call_count == reads + 1
            # The next ask an instant before the wait is over sends nothing; at the wait, it reads.
            wait = catalog._next_read - clock.now
            clock.now += wait - 0.001
            adapter.context_limit()
            assert models.call_count == reads + 1
            clock.now += 0.001
            waits.append(wait)
        adapter.close()
    assert waits[:4] == [LIST_REREAD_AFTER * 2**n for n in range(4)]
    assert max(waits) == LIST_REREAD_CAP
    assert waits[-1] == LIST_REREAD_CAP


def test_an_outage_is_one_warning_however_many_reads_fail(caplog):
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(return_value=httpx.Response(503, json={}))
        start = clock.now
        # Each call is past the wait the failure before it set (5, then 10, then 20 s): four reads.
        _wake(router, clock, at=[start, start + 10, start + 40, start + 100])
        assert models.call_count == 4
    warnings = [r for r in caplog.records if "Could not read the model list" in r.getMessage()]
    assert len(warnings) == 1
    assert "cost_gap=rates_unavailable" in warnings[0].getMessage()


def test_the_context_limit_is_read_again_too():
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(
            side_effect=[
                httpx.Response(500, json={}),
                httpx.Response(200, json=_models(_row(MODEL, PLAIN, context=524288))),
            ]
        )
        adapter = _adapter(catalog=ModelCatalog(clock=clock))
        assert adapter.context_limit() is None
        clock.now += LIST_REREAD_AFTER
        assert adapter.context_limit() == 524288
        adapter.close()


def test_a_read_failure_between_calls_does_not_unprice_a_call(gaps):
    """The list this process read seconds ago prices a call whose own wake could not read it."""
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(200, json=LIST), httpx.ConnectError("reset")]
        )
        (first,) = _wake(router, clock, at=[clock.now])
        (second,) = _wake(router, clock, at=[clock.now + 30])
    assert _cost_of(first) == _cost_of(second) == pytest.approx(0.00022)
    assert "cost_basis=computed" in second
    assert "cost_gap" not in second
    assert not gaps()


def test_a_catalog_that_reads_later_holds_its_own_list_not_the_fallback():
    clock = _Clock()
    newer = _models(_row(MODEL, {**PLAIN, "output_per_m": 1.0}))
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[
                httpx.Response(200, json=LIST),
                httpx.Response(503, json={}),
                httpx.Response(200, json=newer),
            ]
        )
        _wake(router, clock, at=[clock.now])
        start = clock.now
        lines = _wake(router, clock, at=[start, start + LIST_REREAD_AFTER, start + 6])
        assert models.call_count == 3
    # Priced from the earlier list while its own read failed, then from its own once it answered.
    assert [_cost_of(line) for line in lines] == [
        pytest.approx(0.00022),
        pytest.approx(0.00032),
        pytest.approx(0.00032),
    ]


def test_another_keys_list_never_prices_a_call(gaps):
    """The price on the list may be the account's own, so the fallback is one key's."""
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(200, json=LIST), httpx.ConnectError("reset")]
        )
        _wake(router, clock, at=[clock.now])
        (line,) = _wake(router, clock, at=[clock.now + 1], key=OTHER_KEY)
    assert _cost_of(line) is None
    assert "cost_gap=rates_unavailable" in line


def test_another_hosts_list_never_prices_a_call(gaps):
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(200, json=LIST))
        router.get(f"{OTHER_HOST}/models").mock(return_value=httpx.Response(503, json={}))
        router.post(f"{OTHER_HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        _wake(router, clock, at=[clock.now])
        # The same clock, so the list is refused for its host and never for its age.
        adapter = OpenAIProvider(
            MODEL,
            api_key=FAKE_KEY,
            base_url=OTHER_HOST,
            provider=VENDOR,
            surface="chat",
            catalog=ModelCatalog(clock=clock),
        )
        with capture_llm_call() as call:
            adapter.chat([Message.user("hi")])
        adapter.close()
    assert call.cost is None
    assert call.cost_gap == "rates_unavailable"


def test_a_list_older_than_the_bound_prices_nothing(gaps):
    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(
            side_effect=[httpx.Response(200, json=LIST), httpx.Response(503, json={})]
        )
        _wake(router, clock, at=[clock.now])
        (line,) = _wake(router, clock, at=[clock.now + LIST_FALLBACK_MAX_AGE + 1])
    assert _cost_of(line) is None
    assert "cost_gap=rates_unavailable" in line
    assert gaps() == [GAP]


def test_the_fallback_holds_a_digest_of_the_key_never_the_key():
    from basecradle_harness import _openai

    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(200, json=LIST))
        _wake(router, clock, at=[clock.now])
    assert FAKE_KEY not in repr(_openai._LAST_LISTS)
    ((host, digest),) = _openai._LAST_LISTS
    assert host == HOST
    assert len(digest) == 64


def test_a_capturing_caller_is_handed_the_gap():
    """The describer writes its own line (`capture_llm_call`), so the gap must reach it."""
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(503, json={}))
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        adapter = _adapter()
        with capture_llm_call() as call:
            adapter.chat([Message.user("describe")])
        adapter.close()
    assert call.cost is None
    assert call.cost_gap == "rates_unavailable"


@pytest.mark.parametrize(
    ("cost", "usage"),
    [(0.01, USAGE), (None, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})],
    ids=["beside_a_cost", "beside_no_usage"],
)
def test_a_gap_is_never_rendered_where_nothing_is_missing(caplog, cost, usage):
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    log_llm_call(
        provider=VENDOR,
        model=MODEL,
        seconds=1.0,
        usage=usage,
        cost=cost,
        cost_gap="rates_unavailable",
    )
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("llm end ")]
    assert "cost_gap" not in line


def test_a_list_that_hangs_is_waited_on_for_a_fifth_of_the_wake_at_most():
    """A read is synchronous, so the wait after one is never shorter than the read took, times four."""
    clock = _Clock()
    catalog = ModelCatalog(clock=clock)
    start = clock.now

    def hang(request):
        clock.now += 60.0  # the read runs to its whole timeout
        raise httpx.ReadTimeout("timed out", request=request)

    with respx.mock(assert_all_mocked=True) as router:
        route = router.get(f"{HOST}/models").mock(side_effect=hang)
        adapter = _adapter(catalog=catalog)
        adapter.context_limit()
        assert catalog._next_read - clock.now == LIST_REREAD_SLOWDOWN * 60.0
        # The first hour of a wake asking every second: the doubling waits alone (5, 10, 20, 40 s)
        # are shorter than the read, and would spend a quarter of it inside the read.
        while clock.now < start + 3600:
            adapter.context_limit()
            clock.now += 1.0
        adapter.close()
    assert route.call_count * 60.0 <= 3600 / (1 + LIST_REREAD_SLOWDOWN)


@pytest.mark.parametrize(
    "listed", [_models(), _models({"object": "model"})], ids=["empty", "no_ids"]
)
def test_a_list_that_names_no_model_is_a_failed_read_and_never_replaces_a_good_one(gaps, listed):
    from basecradle_harness import _openai

    clock = _Clock()
    with respx.mock(assert_all_mocked=True) as router:
        models = router.get(f"{HOST}/models").mock(
            side_effect=[
                httpx.Response(200, json=LIST),
                httpx.Response(200, json=listed),
                httpx.Response(200, json=LIST),
            ]
        )
        _wake(router, clock, at=[clock.now])
        start = clock.now
        lines = _wake(router, clock, at=[start, start + LIST_REREAD_AFTER])
        assert models.call_count == 3
    # Priced from the good list while its own read named nothing, then from its own good read.
    assert [_cost_of(line) for line in lines] == [pytest.approx(0.00022)] * 2
    assert _openai._LAST_LISTS[next(iter(_openai._LAST_LISTS))][1]
    assert not gaps()


def test_the_describers_line_carries_the_gap(caplog):
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{HOST}/models").mock(return_value=httpx.Response(503, json={}))
        router.post(f"{HOST}/chat/completions").mock(
            return_value=httpx.Response(200, json=_reply())
        )
        adapter = _adapter()
        image = ImageContent(url="data:image/png;base64,iVBORw0KGgo=", alt="cat.png")
        assert Describer(adapter, MODEL).describe_images([image])
        adapter.close()
    (line,) = [
        plain(r.getMessage()) for r in caplog.records if r.getMessage().startswith("llm end ")
    ]
    assert "purpose=helper" in line
    assert "cost_gap=rates_unavailable" in line
    assert " cost=" not in line


@pytest.mark.parametrize("outcome", ["retrying", "failed"])
def test_a_decision_line_never_carries_a_gap(caplog, outcome):
    caplog.set_level(logging.INFO, logger="basecradle_harness")
    log_llm_call(
        provider=VENDOR,
        model=MODEL,
        seconds=None,
        usage=USAGE,
        outcome=outcome,
        reason="server_error",
        cost_gap="rates_unavailable",
    )
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("llm end ")]
    assert "cost_gap" not in line
