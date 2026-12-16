"""A wake that gives up on an outage exits 75 and tells the timeline once (issue #951).

`@origin`'s ruling of 2026-11-20 is the contract these tests pin: *when a wake gives up for a
temporary reason, the timeline is told once, plainly; and success resets it.* Before it, a rate
limit, a vendor that was down or a dropped connection that outlasted every in-call retry ended the
wake silently: the work stayed pending, nothing woke the agent again, and the person who wrote saw
nothing (2026-11-02).

The router's half is basecradle-router#527: a wake that exits ``75`` is tried four times in all
(at once, then at about 1, 5 and 30 minutes), and each attempt is told which it is through
``BASECRADLE_WAKE_ATTEMPT`` and ``BASECRADLE_WAKE_ATTEMPTS``. Only the last one speaks.
"""

from __future__ import annotations

import argparse
import logging

import httpx
import pytest
import respx
from basecradle import BaseCradleError

from basecradle_harness import (
    Message,
    MessagesTool,
    ProviderAuthError,
    ProviderBillingError,
    ProviderConnectionError,
    ProviderContextLengthError,
    ProviderPayloadTooLargeError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderServerError,
    ProviderTimeoutError,
    ToolCall,
)
from basecradle_harness import _attempts as attempts_module
from basecradle_harness import _wake as wake_module
from basecradle_harness._attempts import (
    WAKE_ATTEMPT_ENV,
    WAKE_ATTEMPTS_ENV,
    WAKE_TRIES_ENV,
    WAKE_TRY_ENV,
    another_attempt_follows,
    another_try_follows,
    last_attempt,
)
from basecradle_harness._cleanup import enumerate_artifacts
from basecradle_harness._exceptions import TRANSIENT_FAILURES, ProviderAPIError
from basecradle_harness._observability import RED, RESET
from basecradle_harness._report import (
    STALL_DETAIL_CAP,
    OutageState,
    is_outage,
    outage_body,
)
from basecradle_harness._stop import WakeStopped
from basecradle_harness._wake import (
    EX_TEMPFAIL,
    ClaimStore,
    MarkStore,
)
from tests.conftest import plain
from tests.test_wake import (
    A1,
    BC_URL,
    E1,
    M0,
    M1,
    M2,
    M4,
    PNG_BYTES,
    REPLY,
    T0,
    TIMELINE_UUID,
    CountingProvider,
    RaisingProvider,
    _locked_problem,
    _posts,
    asset,
    asset_page,
    build_wake,
    dashboard,
    event,
    event_page,
    message,
    page,
    serve_messages,
    task,
    task_page,
    timeline,
)

MESSAGES_URL = f"/timelines/{TIMELINE_UUID}/messages"
#: A peer's message newer than every fixture message, `REPLY` (the posted notice) and `M4` included.
M5 = "019e7757-2b3c-7d4e-8f50-6b7c8d9e0f1a"
DOWN = "Upstream provider returned 503: service temporarily unavailable"
NOTICE = "Automatic notice from this agent's harness"


@pytest.fixture
def platform():
    """The respx-mocked platform, with the timeline's post route named so a test can refuse it."""
    with respx.mock(base_url=BC_URL, assert_all_called=False) as router:
        router.get("/users/dashboard").mock(return_value=httpx.Response(200, json=dashboard()))
        router.get(f"/timelines/{TIMELINE_UUID}").mock(
            return_value=httpx.Response(200, json=timeline())
        )
        router.post(MESSAGES_URL, name="post").mock(
            return_value=httpx.Response(
                201, json={"message": message(uuid=REPLY, body="reply", mine=True)}
            )
        )
        router.get("/assets").mock(return_value=httpx.Response(200, json=asset_page()))
        router.get("/webhook_events").mock(return_value=httpx.Response(200, json=event_page()))
        router.get("/tasks").mock(return_value=httpx.Response(200, json=task_page()))
        router.get(path__regex=r"^/blobs/").mock(
            return_value=httpx.Response(200, content=PNG_BYTES)
        )
        yield router


@pytest.fixture
def attempt(monkeypatch):
    """Set the router's attempt pair, as `basecradle-router#527` exports it on a real wake."""

    def set_attempt(number: int, of: int = 4) -> None:
        monkeypatch.setenv(WAKE_ATTEMPT_ENV, str(number))
        monkeypatch.setenv(WAKE_ATTEMPTS_ENV, str(of))

    monkeypatch.delenv(WAKE_ATTEMPT_ENV, raising=False)
    monkeypatch.delenv(WAKE_ATTEMPTS_ENV, raising=False)
    return set_attempt


def _down() -> ProviderServerError:
    return ProviderServerError(DOWN, status_code=503)


def _agent(home, provider):
    """One router-spawned wake over `home`, with the engine's backoff neutered."""
    agent, _ = build_wake(home, provider, tools=[MessagesTool()])
    agent.harness.engine._sleep = lambda _seconds: None
    return agent


def _notices(platform) -> list[str]:
    return [body for body in _posts(platform) if body.startswith(NOTICE)]


def _wake_once(monkeypatch, agent) -> int:
    """The entrypoint's own verdict for `agent`'s wake — its exit code, through `_wake_once`."""
    monkeypatch.setattr(wake_module.WakeAgent, "from_env", classmethod(lambda cls, **_: agent))
    args = argparse.Namespace(timeline=TIMELINE_UUID, message=None, event=None, asset=None)
    stopped, code = wake_module._wake_once(args)
    assert stopped is None
    return code


# --- what an outage is ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ProviderServerError("down", status_code=503),
        ProviderRateLimitError("slow down", status_code=429),
        ProviderConnectionError("connection reset"),
        ProviderTimeoutError("did not answer in time"),
        ProviderResponseError("unparseable body"),
    ],
    ids=["server_error", "rate_limited", "transport", "timeout", "invalid_response"],
)
def test_every_fault_the_engine_retries_is_an_outage(error):
    assert is_outage(error)


@pytest.mark.parametrize(
    "error",
    [
        ProviderBillingError("billing", status_code=402),
        ProviderAuthError("bad key", status_code=401),
        ProviderPayloadTooLargeError("too large", status_code=413),
        ProviderContextLengthError("too long", status_code=400),
        ProviderAPIError("malformed request", status_code=400),
        ValueError("a harness fault"),
    ],
    ids=["billing", "auth", "payload_too_large", "context_length", "api_error", "harness"],
)
def test_nothing_that_needs_a_human_or_a_fix_is_an_outage(error):
    """A config-class refusal is dead until a human acts, and a permanent one is a verdict on the
    content: a later wake would fail identically, so neither earns the router's patient retry."""
    assert not is_outage(error)


def test_the_outage_class_is_the_class_the_engine_retries():
    """One tuple at both distances: retried in the call, re-woken when it outlasts the retry."""
    from basecradle_harness._engine import _TRANSIENT

    assert _TRANSIENT is TRANSIENT_FAILURES


# --- the notice ----------------------------------------------------------------------------------


def test_the_notice_is_the_harness_speaking_for_itself_with_the_vendors_words():
    body = outage_body(provider="openrouter", exc=_down())

    assert body.startswith(f"{NOTICE} — its model did not write this. ")
    assert "its calls to OpenRouter kept failing" in body  # the vendor's own casing
    assert DOWN in body  # verbatim, never softened
    assert "Nothing is lost" in body
    assert "will be picked up on the next wake" in body
    assert "a new message on this timeline starts one" in body  # what makes the promise true


#: A fabricated OpenRouter key, and a vendor's error echoing it beside a made-up line.
SENTINEL_KEY = "sk-or-v1-0f3a9c2b7d4e6f8a1b3c5d7e9f0a2b4c6d8e0f1a3b5c7d9e"
ECHOED = f"Bad gateway for key Bearer {SENTINEL_KEY}, EXAMPLE_TOKEN=not-a-real-value-12345"


@pytest.mark.parametrize("held", [True, False])
def test_a_notice_that_would_carry_a_held_key_is_posted_without_the_vendors_text(monkeypatch, held):
    """And one whose text carries no key this process holds quotes it as written (issue #1092)."""
    if held:
        monkeypatch.setenv("AI_API_KEY", SENTINEL_KEY)
    else:
        monkeypatch.delenv("AI_API_KEY", raising=False)
    echoed = ProviderServerError(
        "down", status_code=502, body='{"error": {"message": "' + ECHOED + '"}}'
    )

    body = outage_body(provider="openrouter", exc=echoed)

    shown = (
        "the provider's error text is not shown here because it carries one of this agent's keys; "
        "the failure is recorded in the agent's log"
        if held
        else ECHOED
    )
    assert body == (
        f"{NOTICE} — its model did not write this. The agent could not finish answering here: its "
        f"calls to OpenRouter kept failing ({shown}), and the harness has stopped retrying for "
        "now. This kind of failure is usually temporary. Nothing is lost: what is waiting here is "
        "kept and will be picked up on the next wake, and a new message on this timeline starts "
        "one."
    )


def test_a_key_the_cut_would_split_is_found_before_the_cut(monkeypatch):
    key = "fake.key.with.dots.in.it.0123456789"  # dots are cut points, so a cut could fall inside
    monkeypatch.setenv("AI_API_KEY", key)
    for offset in range(STALL_DETAIL_CAP - 50, STALL_DETAIL_CAP + 2):
        down = ProviderServerError("x " * (offset // 2) + key, status_code=502)
        body = outage_body(provider="openrouter", exc=down)
        assert "fake" not in body, body


def test_the_notice_cuts_an_error_page_short():
    """A vendor that is down answers with an HTML page as often as with a sentence."""
    page_text = "<html>" + "x" * (STALL_DETAIL_CAP * 4) + "</html>"
    body = outage_body(provider="openai", exc=ProviderServerError(page_text, status_code=502))

    assert "x" * (STALL_DETAIL_CAP + 1) not in body
    assert "Nothing is lost" in body  # the sentence that says what to do survives the cut


def test_an_unknown_provider_still_reads_as_a_sentence():
    body = outage_body(provider=None, exc=_down())

    assert "its calls to the model provider kept failing" in body


# --- the last attempt ----------------------------------------------------------------------------


def test_no_attempt_variables_is_not_a_last_attempt(attempt):
    assert not last_attempt()


@pytest.mark.parametrize(("number", "of", "last"), [(1, 4, False), (3, 4, False), (4, 4, True)])
def test_the_last_attempt_is_the_one_whose_number_is_the_count(attempt, number, of, last):
    attempt(number, of)

    assert last_attempt() is last


def test_an_attempt_past_the_count_is_read_as_last(attempt):
    attempt(5, 4)

    assert last_attempt()


@pytest.mark.parametrize(
    ("number", "of"), [("four", "4"), ("0", "4"), ("4", ""), ("", "4"), ("-1", "-1")]
)
def test_a_broken_attempt_pair_is_not_last_and_says_so(monkeypatch, caplog, number, of):
    """The router's contract broken costs a notice not posted, never one posted early."""
    monkeypatch.setattr(attempts_module, "_reported", set())
    monkeypatch.setenv(WAKE_ATTEMPT_ENV, number)
    monkeypatch.setenv(WAKE_ATTEMPTS_ENV, of)

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        assert not last_attempt()

    assert any(WAKE_ATTEMPT_ENV in r.getMessage() for r in caplog.records)


# --- a wake that gives up on an outage -----------------------------------------------------------


def test_an_outage_before_the_last_attempt_posts_nothing(platform, tmp_path, attempt):
    """Every earlier attempt is followed by another, which may simply succeed."""
    for number in (1, 2, 3):
        attempt(number)
        serve_messages(platform, page(message(uuid=M0, body="are you there?")))
        agent = _agent(tmp_path, RaisingProvider(_down()))
        with pytest.raises(ProviderServerError):
            agent.wake()
        assert agent.gave_up is not None

    assert _posts(platform) == []
    assert MarkStore(tmp_path).get(TIMELINE_UUID) is None  # still pending


def test_a_wake_with_no_attempt_variables_posts_nothing(platform, tmp_path, attempt):
    """A wake run by hand, or by a router that predates the variables, behaves as before."""
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    agent = _agent(tmp_path, RaisingProvider(_down()))

    with pytest.raises(ProviderServerError):
        agent.wake()

    assert _posts(platform) == []


def test_the_last_attempt_tells_the_timeline_once(platform, tmp_path, attempt, caplog):
    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    provider = RaisingProvider(_down())
    agent = _agent(tmp_path, provider)

    # The fault still ends the wake, as before.
    with (
        caplog.at_level(logging.INFO, logger="basecradle_harness"),
        pytest.raises(ProviderServerError),
    ):
        agent.wake()

    (notice,) = _notices(platform)
    assert DOWN in notice
    assert provider.prompts == []  # model-free: the model only raised
    assert MarkStore(tmp_path).get(TIMELINE_UUID) is None  # the message is kept, pending
    claim = ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages")
    assert claim is not None and claim.phase == "in-flight"
    # One line under the telemetry contract, on the existing head, in the Failure tier.
    lines = [r.getMessage() for r in caplog.records]
    (line,) = [m for m in lines if m.startswith(f"{RED}wake reported_failure{RESET} ")]
    assert "kind=outage" in line
    assert "reason=server_error" in line
    assert "provider=openai" in line
    assert f"timeline={TIMELINE_UUID}" in line
    # The notice counts as what the wake put on the timeline.
    (end,) = [m for m in lines if "wake end" in m]
    assert "posted=1" in end and "outcome=error" in end


def test_one_outage_is_told_once_across_deliveries(platform, tmp_path, attempt):
    """A later delivery's last attempt during the same outage stays quiet."""
    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    with pytest.raises(ProviderServerError):
        _agent(tmp_path, RaisingProvider(_down())).wake()
    # Two later deliveries, each a peer's new message: each is attempted, neither is told again.
    timeline_so_far = [message(uuid=M0, body="are you there?")]
    for newer in (M4, M5):
        timeline_so_far.insert(0, message(uuid=newer, body="hello?"))
        serve_messages(platform, page(*timeline_so_far))
        with pytest.raises(ProviderServerError):
            _agent(tmp_path, RaisingProvider(_down())).wake()

    assert len(_notices(platform)) == 1


def test_success_resets_the_debounce_so_the_next_outage_is_told(platform, tmp_path, attempt):
    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    with pytest.raises(ProviderServerError):
        _agent(tmp_path, RaisingProvider(_down())).wake()
    assert OutageState(tmp_path).noted(TIMELINE_UUID)

    # The vendor answers again, and a peer's new message starts the wake: the pending message is
    # answered with it and the marker cleared.
    serve_messages(
        platform,
        page(message(uuid=M4, body="still there?"), message(uuid=M0, body="are you there?")),
    )
    healthy = CountingProvider()
    _agent(tmp_path, healthy).wake()
    assert healthy.prompts != []
    assert not OutageState(tmp_path).noted(TIMELINE_UUID)

    # The next outage is a new one, and the timeline is told again.
    serve_messages(
        platform, page(message(uuid=M5, body="and now?"), message(uuid=M4, body="still there?"))
    )
    with pytest.raises(ProviderServerError):
        _agent(tmp_path, RaisingProvider(_down())).wake()
    assert len(_notices(platform)) == 2


def test_a_refused_notice_is_tried_again_by_the_next_last_attempt(platform, tmp_path, attempt):
    """A post the platform refused told nobody, so the marker is not written."""
    attempt(4)
    platform.routes["post"].mock(return_value=httpx.Response(403, json=_locked_problem()))
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    with pytest.raises(ProviderServerError):
        _agent(tmp_path, RaisingProvider(_down())).wake()
    assert not OutageState(tmp_path).noted(TIMELINE_UUID)

    platform.routes["post"].mock(
        return_value=httpx.Response(
            201, json={"message": message(uuid=REPLY, body="reply", mine=True)}
        )
    )
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    with pytest.raises(ProviderServerError):
        _agent(tmp_path, RaisingProvider(_down())).wake()

    assert OutageState(tmp_path).noted(TIMELINE_UUID)
    assert len(_notices(platform)) == 2  # the refused attempt, then the one that landed


# --- the exit code -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ProviderServerError(DOWN, status_code=503),
        ProviderRateLimitError("rate limited", status_code=429),
        ProviderConnectionError("connection reset by peer"),
        ProviderTimeoutError("did not answer in time"),
    ],
    ids=["server_error", "rate_limited", "transport", "timeout"],
)
def test_a_wake_that_gives_up_on_an_outage_exits_75(platform, tmp_path, monkeypatch, error):
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))

    assert _wake_once(monkeypatch, _agent(tmp_path, RaisingProvider(error))) == EX_TEMPFAIL == 75


def test_an_auth_failure_keeps_exit_1(platform, tmp_path, monkeypatch):
    """Dead until a human fixes the key: the router's patient schedule would only repeat it."""
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    error = ProviderAuthError("invalid api key", status_code=401)

    assert _wake_once(monkeypatch, _agent(tmp_path, RaisingProvider(error))) == 1


def test_a_reported_failure_keeps_exit_0(platform, tmp_path, monkeypatch):
    """Out of funds is reported and handled by the wake itself, exactly as before."""
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    error = ProviderBillingError("billing", status_code=402)

    assert _wake_once(monkeypatch, _agent(tmp_path, RaisingProvider(error))) == 0


def test_a_healthy_wake_keeps_exit_0(platform, tmp_path, monkeypatch):
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))

    assert _wake_once(monkeypatch, _agent(tmp_path, CountingProvider())) == 0


# --- a resume that fails on an outage ------------------------------------------------------------


class _SpeaksThenFails:
    """A turn that posts once and then dies on `error`; a later wake's resume dies on it too."""

    provider, model = "openrouter", "z-ai/glm-5.2"

    def __init__(self, error: Exception, *, speaks: bool = True) -> None:
        self.error = error
        self.speaks = speaks
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.speaks and self.calls == 1:
            return Message.assistant(
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        name="messages",
                        arguments={"action": "create", "body": "On it."},
                    )
                ]
            )
        raise self.error


def _died_mid_tool_chain(platform, home, error):
    serve_messages(platform, page(message(uuid=M0, body="audit the repo")))
    with pytest.raises(type(error)):
        _agent(home, _SpeaksThenFails(error)).wake()


def test_a_resume_that_fails_on_an_outage_exits_75_and_tells_the_last_attempt(
    platform, tmp_path, monkeypatch, attempt
):
    """The resume's failure is absorbed so the wake can answer the rest, but its item still waits
    on a wake nothing else will start, so this wake gave up on it."""
    _died_mid_tool_chain(platform, tmp_path, _down())

    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="audit the repo")))
    brain = _SpeaksThenFails(_down(), speaks=False)
    agent = _agent(tmp_path, brain)

    assert _wake_once(monkeypatch, agent) == EX_TEMPFAIL
    assert brain.calls >= 1  # it did resume
    assert len(_notices(platform)) == 1
    claim = ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages")
    assert claim is not None and claim.phase == "in-flight"  # kept, for the next wake


def test_a_resume_that_timed_out_on_the_turn_is_not_an_outage(
    platform, tmp_path, monkeypatch, attempt
):
    """Issue #589: a resume out of the harness's own budget is the turn's fault and counts toward
    the ceiling. A patient router retry would spend that ceiling on a slow vendor within minutes,
    so it keeps the exit and the silence it had."""
    timed_out = ProviderTimeoutError("did not answer in time")
    _died_mid_tool_chain(platform, tmp_path, timed_out)

    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="audit the repo")))
    brain = _SpeaksThenFails(timed_out, speaks=False)
    agent = _agent(tmp_path, brain)

    assert _wake_once(monkeypatch, agent) == 0
    assert brain.calls >= 1
    assert _notices(platform) == []
    claim = ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages")
    assert claim is not None and (claim.phase, claim.resumes) == ("in-flight", 1)


def test_a_resume_that_fails_on_a_fault_that_is_not_an_outage_keeps_exit_0(
    platform, tmp_path, monkeypatch, attempt
):
    """The same ``except`` absorbs faults that are not an outage, and they keep the code they had."""
    _died_mid_tool_chain(platform, tmp_path, _down())

    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="audit the repo")))
    brain = _SpeaksThenFails(ProviderAuthError("invalid api key", status_code=401), speaks=False)
    agent = _agent(tmp_path, brain)

    assert _wake_once(monkeypatch, agent) == 0
    assert brain.calls >= 1  # it did resume, and failed there
    assert _notices(platform) == []
    claim = ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages")
    assert claim is not None and claim.phase == "in-flight"


def test_the_latest_failure_of_an_item_decides(platform, tmp_path):
    """An item a later pass failed some other way is no longer waiting on the outage."""
    serve_messages(platform, page())
    agent = _agent(tmp_path, CountingProvider())

    agent._note_outage("messages", M0, _down())
    assert agent._outage_left() is not None
    agent._note_outage("messages", M0, ProviderAuthError("invalid api key", status_code=401))

    assert agent._outage_left() is None


def test_an_item_a_later_pass_finished_is_not_given_up_on(platform, tmp_path):
    serve_messages(platform, page())
    agent = _agent(tmp_path, CountingProvider())
    agent._note_outage("messages", M0, _down())
    assert agent.claims.claim(TIMELINE_UUID, M0, kind="messages")
    assert agent._outage_left() is not None  # in flight: still waiting

    agent.claims.commit(TIMELINE_UUID, M0, kind="messages")

    assert agent._outage_left() is None


# --- success is a call, and a stop is a stop -----------------------------------------------------


def test_the_first_successful_call_resets_the_debounce_even_if_the_turn_then_fails(
    platform, tmp_path, attempt
):
    """A turn whose first call answers and whose next one fails is a new outage, and is told."""
    OutageState(tmp_path).note(TIMELINE_UUID)  # an earlier outage, already announced
    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="audit the repo")))

    with pytest.raises(ProviderServerError):
        _agent(tmp_path, _SpeaksThenFails(_down())).wake()

    assert _posts(platform)[0] == "On it."  # the call that answered
    assert len(_notices(platform)) == 1  # the new outage was told
    assert OutageState(tmp_path).noted(TIMELINE_UUID)


def test_a_stop_while_the_notice_posts_is_settled_as_a_stop(platform, tmp_path, attempt, caplog):
    """The stop lands inside the outage handler, where the stop handler below cannot catch it."""
    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    agent = _agent(tmp_path, RaisingProvider(_down()))

    def stopped(*_args, **_kwargs):
        raise WakeStopped()

    agent._post = stopped

    with caplog.at_level(logging.INFO, logger="basecradle_harness"), pytest.raises(WakeStopped):
        agent.wake()

    claim = ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages")
    assert claim is not None and claim.phase == "abandoned"  # settled, never resumed as a crash
    (end,) = [r.getMessage() for r in caplog.records if "wake end" in r.getMessage()]
    assert "outcome=stopped" in plain(end) and "signal=TERM" in plain(end)


# --- what the notice leaves behind ---------------------------------------------------------------


def test_the_orphan_sweep_purges_a_deleted_timelines_outage_marker(tmp_path):
    """Whatever creates, cleans up: the marker goes with the timeline it was written for."""
    OutageState(tmp_path).note(TIMELINE_UUID)

    artifacts = enumerate_artifacts(tmp_path)

    assert artifacts[TIMELINE_UUID] == [tmp_path / "outage" / f"{TIMELINE_UUID}.notified"]


# --- a retried attempt is not a failure (issue #957) ---------------------------------------------
#
# `@origin`, on the live proof of #951: *"'fail' shouldn't alarm until it has failed! NOT while it
# is still trying!"* While another attempt follows, a wake that gives up on an outage is deferred:
# `wake end … outcome=deferred`, the exhausted call's `llm … outcome=failed` at WARNING, and no
# ERROR line of any kind (the capital's amendment adds `wake failed` to the two the issue named).


def _errors(caplog) -> list[str]:
    return [plain(r.getMessage()) for r in caplog.records if r.levelno >= logging.ERROR]


def _lines(caplog, prefix: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if plain(r.getMessage()).startswith(prefix)]


def test_no_attempt_variables_is_no_promise_of_another(attempt):
    assert not another_attempt_follows()


@pytest.mark.parametrize(
    ("number", "of", "follows"), [(1, 4, True), (3, 4, True), (4, 4, False), (5, 4, False)]
)
def test_another_attempt_follows_every_attempt_but_the_last(attempt, number, of, follows):
    attempt(number, of)

    assert another_attempt_follows() is follows


@pytest.mark.parametrize(("number", "of"), [("four", "4"), ("0", "4"), ("", "4"), ("2", "")])
def test_a_broken_attempt_pair_promises_no_other_attempt(monkeypatch, number, of):
    """Nothing promises the next attempt, so the outage stays the failure it was."""
    monkeypatch.setenv(WAKE_ATTEMPT_ENV, number)
    monkeypatch.setenv(WAKE_ATTEMPTS_ENV, of)

    assert not another_attempt_follows()


@pytest.mark.parametrize("number", [1, 2, 3])
def test_a_non_final_attempt_that_gives_up_is_deferred_and_writes_no_error(
    platform, tmp_path, monkeypatch, attempt, caplog, number
):
    attempt(number)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, RaisingProvider(_down())))

    assert code == EX_TEMPFAIL
    assert _errors(caplog) == []
    (end,) = _lines(caplog, "wake end ")
    assert "outcome=deferred" in plain(end.getMessage())
    (failed,) = [r for r in _lines(caplog, "llm end ") if "outcome=failed" in r.getMessage()]
    assert failed.levelno == logging.WARNING
    assert "reason=server_error" in plain(failed.getMessage())
    # Not a `wake failed` at any level, and never re-headed as the per-item `wake deferred`.
    assert _lines(caplog, "wake failed") == []
    assert _lines(caplog, "wake deferred") == []
    assert _notices(platform) == []
    claim = ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages")
    assert claim is not None and claim.phase == "in-flight"  # kept for the next attempt


def test_a_non_final_attempt_whose_resume_absorbed_the_outage_is_deferred_too(
    platform, tmp_path, monkeypatch, attempt, caplog
):
    _died_mid_tool_chain(platform, tmp_path, _down())

    attempt(2)
    serve_messages(platform, page(message(uuid=M0, body="audit the repo")))
    brain = _SpeaksThenFails(_down(), speaks=False)
    caplog.clear()  # only this wake's lines
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, brain))

    assert code == EX_TEMPFAIL
    assert brain.calls >= 1  # it did resume
    assert _errors(caplog) == []
    (end,) = _lines(caplog, "wake end ")
    assert "outcome=deferred" in plain(end.getMessage())
    # The resume's traceback is kept, at WARNING.
    (resume,) = _lines(caplog, "Resuming the interrupted turn failed")
    assert resume.levelno == logging.WARNING and resume.exc_info is not None


@pytest.mark.parametrize("last", [True, False], ids=["last_attempt", "outside_the_router"])
def test_the_last_attempt_and_a_wake_outside_the_router_still_fail(
    platform, tmp_path, monkeypatch, attempt, caplog, last
):
    """Nothing changes where no attempt follows: `outcome=error`, the ERROR lines, exit 75."""
    if last:
        attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, RaisingProvider(_down())))

    assert code == EX_TEMPFAIL
    (end,) = _lines(caplog, "wake end ")
    assert "outcome=error" in plain(end.getMessage())
    (failed,) = [r for r in _lines(caplog, "llm end ") if "outcome=failed" in r.getMessage()]
    assert failed.levelno == logging.ERROR
    (wake_failed,) = _lines(caplog, "wake failed")
    assert wake_failed.levelno == logging.ERROR
    assert len(_notices(platform)) == (1 if last else 0)


def test_a_give_up_the_engine_catches_itself_keeps_its_error_on_any_attempt(
    platform, tmp_path, attempt, caplog
):
    """The reserve summary's give-up never reaches the wake, so no attempt follows it."""
    attempt(1)
    serve_messages(platform, page())
    engine = _agent(tmp_path, RaisingProvider(_down())).harness.engine

    for deferrable, level in ((True, logging.WARNING), (False, logging.ERROR)):
        caplog.clear()
        with (
            caplog.at_level(logging.DEBUG, logger="basecradle_harness"),
            pytest.raises(ProviderServerError),
        ):
            engine._chat([Message.user("hello")], None, deferrable=deferrable)
        (failed,) = [r for r in _lines(caplog, "llm end ") if "outcome=failed" in r.getMessage()]
        assert failed.levelno == level


# --- the notice does not start a chain of its own (issue #957) -----------------------------------


def _notice_item():
    return message(uuid=REPLY, body=f"{NOTICE} — its model did not write this.", mine=True)


def _told(platform, home, attempt) -> None:
    """The router's last attempt gives up and posts the notice (uuid `REPLY`)."""
    attempt(4)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    with pytest.raises(ProviderServerError):
        _agent(home, RaisingProvider(_down())).wake()
    assert OutageState(home).notice(TIMELINE_UUID) == REPLY


def test_the_notices_own_delivery_does_not_attempt_the_waiting_work(
    platform, tmp_path, monkeypatch, attempt, caplog
):
    _told(platform, tmp_path, attempt)

    # The notice's delivery: the router's first attempt at it, nothing on the timeline after it.
    attempt(1)
    serve_messages(platform, page(_notice_item(), message(uuid=M0, body="are you there?")))
    brain = RaisingProvider(_down())
    caplog.clear()  # only this wake's lines
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, brain))

    assert code == 0  # no 75, so no second chain
    assert brain.calls == 0  # the waiting work was not attempted
    assert _errors(caplog) == []
    (skipped,) = _lines(caplog, "wake skipped ")
    assert "reason=outage_notice" in plain(skipped.getMessage())
    (end,) = _lines(caplog, "wake end ")
    assert "outcome=ok" in plain(end.getMessage())
    # Kept exactly as the notice says, for the next wake.
    claim = ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages")
    assert claim is not None and claim.phase == "in-flight"
    assert MarkStore(tmp_path).get(TIMELINE_UUID) is None
    assert OutageState(tmp_path).notice(TIMELINE_UUID) == REPLY
    assert len(_notices(platform)) == 1


def test_a_peers_new_message_after_the_notice_starts_the_waiting_work(platform, tmp_path, attempt):
    _told(platform, tmp_path, attempt)

    attempt(1)
    serve_messages(
        platform,
        page(
            message(uuid=M4, body="hello?"),
            _notice_item(),
            message(uuid=M0, body="are you there?"),
        ),
    )
    healthy = CountingProvider()
    _agent(tmp_path, healthy).wake()

    assert healthy.prompts != []  # the vendor is back, and both messages were answered
    assert not OutageState(tmp_path).noted(TIMELINE_UUID)
    assert ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages").settled


@pytest.mark.parametrize("kind", ["asset", "webhook_event", "task"])
def test_any_new_kind_of_item_after_the_notice_starts_the_waiting_work(
    platform, tmp_path, attempt, kind
):
    """A later event starts the next wake too, not only a message."""
    _told(platform, tmp_path, attempt)
    if kind == "asset":
        newer = asset(uuid=A1, filename="notes.txt", content_type="text/plain")
        platform.get("/assets").mock(return_value=httpx.Response(200, json=asset_page(newer)))
    elif kind == "webhook_event":
        newer = event(uuid=E1, payload={"ping": 1})
        platform.get("/webhook_events").mock(
            return_value=httpx.Response(200, json=event_page(newer))
        )
    else:
        newer = task(uuid=T0, instructions="check the build")
        platform.get("/tasks").mock(return_value=httpx.Response(200, json=task_page(newer)))

    attempt(1)
    serve_messages(platform, page(_notice_item(), message(uuid=M0, body="are you there?")))
    brain = RaisingProvider(_down())
    with pytest.raises(ProviderServerError):
        _agent(tmp_path, brain).wake()

    assert brain.calls > 0  # attempted, and the outage is still on


def test_a_marker_from_before_issue_957_attempts_the_work(platform, tmp_path, attempt):
    """A marker that holds the time, not the notice's uuid, has nothing to compare with."""
    _told(platform, tmp_path, attempt)
    OutageState(tmp_path).note(TIMELINE_UUID)  # rewritten in the pre-#957 shape
    assert OutageState(tmp_path).noted(TIMELINE_UUID)
    assert OutageState(tmp_path).notice(TIMELINE_UUID) is None

    attempt(1)
    serve_messages(platform, page(_notice_item(), message(uuid=M0, body="are you there?")))
    healthy = CountingProvider()
    _agent(tmp_path, healthy).wake()

    assert healthy.prompts != []


def test_a_listing_the_platform_will_not_give_attempts_the_work(platform, tmp_path, attempt):
    """A check that cannot be made leaves the wake to do what it did before."""
    _told(platform, tmp_path, attempt)
    platform.get("/webhook_events").mock(return_value=httpx.Response(503, json={}))

    attempt(1)
    serve_messages(platform, page(_notice_item(), message(uuid=M0, body="are you there?")))
    healthy = CountingProvider()
    agent = _agent(tmp_path, healthy)
    with pytest.raises(BaseCradleError):  # the events reconcile reads the same listing, and fails
        agent.wake()

    assert healthy.prompts != []


def test_a_peers_message_that_landed_during_the_last_attempt_is_not_held(
    platform, tmp_path, attempt
):
    """`M1` arrived after the last attempt read the timeline and before its notice posted, so its
    uuid sorts below the notice's; no wake ever claimed it, so it is new."""
    _told(platform, tmp_path, attempt)

    attempt(1)
    serve_messages(
        platform,
        page(
            _notice_item(),
            message(uuid=M1, body="hello? anyone?"),
            message(uuid=M0, body="are you there?"),
        ),
    )
    brain = RaisingProvider(_down())
    with pytest.raises(ProviderServerError):
        _agent(tmp_path, brain).wake()

    assert brain.calls > 0


def test_a_later_attempt_of_a_delivery_from_before_the_notice_holds(platform, tmp_path, attempt):
    """Its item is claimed, by its own first attempt: it is what the notice says is waiting."""
    _told(platform, tmp_path, attempt)
    assert ClaimStore(tmp_path).claim(TIMELINE_UUID, M1, kind="messages")

    attempt(2)
    serve_messages(
        platform,
        page(
            _notice_item(),
            message(uuid=M1, body="hello? anyone?"),
            message(uuid=M0, body="are you there?"),
        ),
    )
    brain = RaisingProvider(_down())
    assert _agent(tmp_path, brain).wake() == []

    assert brain.calls == 0


def _chain(monkeypatch, platform, home, attempt, *items) -> None:
    """The router's whole chain of four attempts at one delivery, each a real wake that exits 75.

    `items` are the timeline (newest-first) every attempt reads. The last attempt posts the notice.
    """
    serve_messages(platform, page(*items))
    for number in (1, 2, 3, 4):
        attempt(number)
        assert _wake_once(monkeypatch, _agent(home, RaisingProvider(_down()))) == EX_TEMPFAIL
    assert OutageState(home).notice(TIMELINE_UUID) == REPLY
    assert len(_notices(platform)) == 1


@pytest.mark.parametrize("established", [False, True], ids=["first_wake_here", "marked_timeline"])
def test_the_notices_delivery_after_a_whole_chain_holds_and_re_drives_nothing(
    platform, tmp_path, monkeypatch, attempt, caplog, established
):
    """The canary's sequence on 0.204.0 (issue #957, the capital's re-wake): four attempts, the
    last posts the notice, and the notice's delivery wakes the agent. The waiting item `M1` is one a
    dead wake claimed; `M0` is an older peer message. On a timeline the agent is answering for the
    first time there is no mark yet (nothing settled during the outage), so the first wake answered
    the newest message and seeded `M0` as context, unclaimed. That `M0` read as untried, and the
    wake re-drove `M1` into a second chain of attempts."""
    if established:
        MarkStore(tmp_path).set(TIMELINE_UUID, M0)  # `M0` settled before the outage began
    peer_messages = (
        message(uuid=M1, body="are you there?"),
        message(uuid=M0, body="opening the timeline"),
    )
    _chain(monkeypatch, platform, tmp_path, attempt, *peer_messages)
    held = ClaimStore(tmp_path).read(TIMELINE_UUID, M1, kind="messages")
    assert held is not None and held.phase == "in-flight"

    attempt(1)  # the notice's delivery is a delivery of its own
    serve_messages(platform, page(_notice_item(), *peer_messages))
    brain = RaisingProvider(_down())
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, brain))

    assert code == 0  # no 75, so no second chain
    assert brain.calls == 0
    assert _errors(caplog) == []
    assert not [r for r in caplog.records if plain(r.getMessage()).startswith("re-driving ")]
    (skipped,) = _lines(caplog, "wake skipped ")
    assert "reason=outage_notice" in plain(skipped.getMessage())
    # Nothing was touched: the dead wake's claim is exactly as it left it, `M0` is still unclaimed.
    assert ClaimStore(tmp_path).read(TIMELINE_UUID, M1, kind="messages") == held
    assert ClaimStore(tmp_path).read(TIMELINE_UUID, M0, kind="messages") is None
    assert MarkStore(tmp_path).get(TIMELINE_UUID) == (M0 if established else None)
    assert len(_notices(platform)) == 1


def test_a_peers_message_that_landed_during_the_chain_is_not_held_behind_seeded_context(
    platform, tmp_path, monkeypatch, attempt, caplog
):
    """`M2` landed after the last attempt read the timeline: unclaimed and above the newest item a
    wake claimed (`M1`), so it is untried, and the wake that declines the hold says which item."""
    peer_messages = (
        message(uuid=M1, body="are you there?"),
        message(uuid=M0, body="opening the timeline"),
    )
    _chain(monkeypatch, platform, tmp_path, attempt, *peer_messages)

    attempt(1)
    serve_messages(
        platform,
        page(_notice_item(), message(uuid=M2, body="hello? anyone?"), *peer_messages),
    )
    brain = RaisingProvider(_down())
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, brain))

    assert code == EX_TEMPFAIL  # attempted, and the outage is still on
    assert brain.calls > 0
    assert _lines(caplog, "wake skipped ") == []
    (declined,) = [r for r in caplog.records if "has an outage notice" in r.getMessage()]
    assert f"messages item {M2} has not been tried" in declined.getMessage()
    # `M2` was taken up with the waiting work; the seeded `M0` is still context, never claimed.
    claims = ClaimStore(tmp_path)
    assert claims.read(TIMELINE_UUID, M2, kind="messages").phase == "in-flight"
    assert claims.read(TIMELINE_UUID, M0, kind="messages") is None


#: Two peer assets, both older than the notice (`REPLY`), so only the read point can decide them.
A_OLD = "019e7751-9a0b-7c1d-8e2f-3a4b5c6d7e8f"
A_NEW = "019e7752-9a0b-7c1d-8e2f-3a4b5c6d7e90"


@pytest.mark.parametrize("claimed", [True, False], ids=["read_point", "no_read_point"])
def test_a_stream_holds_below_its_read_point_and_attempts_without_one(
    platform, tmp_path, monkeypatch, attempt, claimed
):
    """The read point is per stream. A first wake's asset bootstrap acts on the newest asset only,
    so an older one below a claimed asset was read past and holds; a stream with no claimed item
    has no read point, so an unclaimed peer asset there may never have been reached, and the wake
    attempts the work, as before #957."""
    platform.get("/assets").mock(
        return_value=httpx.Response(
            200,
            json=asset_page(
                asset(uuid=A_NEW, filename="new.txt", content_type="text/plain"),
                asset(uuid=A_OLD, filename="old.txt", content_type="text/plain"),
            ),
        )
    )
    _told(platform, tmp_path, attempt)  # gives up on the messages reconcile, before any asset
    if claimed:
        assert ClaimStore(tmp_path).claim(TIMELINE_UUID, A_NEW, kind="assets")

    attempt(1)
    serve_messages(platform, page(_notice_item(), message(uuid=M0, body="are you there?")))
    brain = RaisingProvider(_down())
    agent = _agent(tmp_path, brain)
    if claimed:
        assert agent.wake() == []
        assert brain.calls == 0
        assert ClaimStore(tmp_path).read(TIMELINE_UUID, A_OLD, kind="assets") is None
    else:
        with pytest.raises(ProviderServerError):
            agent.wake()
        assert brain.calls > 0


def test_a_resume_that_timed_out_on_the_turn_keeps_its_error_on_any_attempt(
    platform, tmp_path, monkeypatch, attempt, caplog
):
    """The turn's fault, not an outage: the wake exits 0, so no attempt follows its give-up."""
    timed_out = ProviderTimeoutError("did not answer in time")
    _died_mid_tool_chain(platform, tmp_path, timed_out)

    attempt(1)
    serve_messages(platform, page(message(uuid=M0, body="audit the repo")))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, _SpeaksThenFails(timed_out, speaks=False)))

    assert code == 0
    (failed,) = [r for r in _lines(caplog, "llm end ") if "outcome=failed" in r.getMessage()]
    assert failed.levelno == logging.ERROR
    (end,) = _lines(caplog, "wake end ")
    assert "outcome=ok" in plain(end.getMessage())


# --- a quick try the router runs again (issue #962) ----------------------------------------------


@pytest.fixture
def quick_try(monkeypatch):
    """Set the router's try pair, as `basecradle-router#533` exports it on every wake."""

    def set_try(number: int, of: int = 3) -> None:
        monkeypatch.setenv(WAKE_TRY_ENV, str(number))
        monkeypatch.setenv(WAKE_TRIES_ENV, str(of))

    monkeypatch.delenv(WAKE_TRY_ENV, raising=False)
    monkeypatch.delenv(WAKE_TRIES_ENV, raising=False)
    return set_try


def _auth_failure() -> ProviderAuthError:
    """A fault that exits `1`: not an outage, so the router's quick try is what runs it again."""
    return ProviderAuthError("invalid api key", status_code=401)


def test_no_try_variables_is_no_promise_of_another(quick_try):
    assert not another_try_follows()


@pytest.mark.parametrize(
    ("number", "of", "follows"),
    [(1, 3, True), (2, 3, True), (3, 3, False), (4, 3, False), (1, 1, False)],
)
def test_another_try_follows_every_try_but_the_last(quick_try, number, of, follows):
    """``1``/``1`` is a probe's pair: it never reads as having a try after it."""
    quick_try(number, of)

    assert another_try_follows() is follows


@pytest.mark.parametrize(("number", "of"), [("one", "3"), ("0", "3"), ("", "3"), ("2", "")])
def test_a_broken_try_pair_promises_no_other_try_and_says_so(monkeypatch, caplog, number, of):
    """A retry is never guessed: the ending stays the failure it was, and the broken pair is named."""
    monkeypatch.setenv(WAKE_TRY_ENV, number)
    monkeypatch.setenv(WAKE_TRIES_ENV, of)
    attempts_module._reported.clear()

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        assert not another_try_follows()

    assert any("try variables" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("number", [1, 2])
def test_an_exit_1_another_try_follows_is_deferred_with_its_error_on_wake_end(
    platform, tmp_path, monkeypatch, quick_try, caplog, number
):
    """The router runs an exit `1` again inside the attempt, so it is not yet a failure (#962)."""
    quick_try(number)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, RaisingProvider(_auth_failure())))

    assert code == 1  # the exit is the router's signal, and it does not move
    assert _errors(caplog) == []
    assert _lines(caplog, "wake failed") == []
    (end,) = _lines(caplog, "wake end ")
    line = plain(end.getMessage())
    assert "outcome=deferred" in line
    assert 'error="invalid api key"' in line


@pytest.mark.parametrize("last", [True, False], ids=["last_try", "outside_the_router"])
def test_the_last_try_and_a_wake_outside_the_router_still_fail(
    platform, tmp_path, monkeypatch, quick_try, caplog, last
):
    """Nothing changes where no try follows: `outcome=error`, no `error=`, and `wake failed`."""
    if last:
        quick_try(3)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))

    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        code = _wake_once(monkeypatch, _agent(tmp_path, RaisingProvider(_auth_failure())))

    assert code == 1
    (end,) = _lines(caplog, "wake end ")
    assert "outcome=error" in plain(end.getMessage())
    assert "error=" not in plain(end.getMessage())
    (wake_failed,) = _lines(caplog, "wake failed")
    assert wake_failed.levelno == logging.ERROR


def test_each_exit_asks_the_pair_the_router_answers_it_with(
    platform, tmp_path, monkeypatch, attempt, quick_try, caplog
):
    """An exit `75` is never quick-retried inside an attempt, and an exit `1` never earns another
    attempt: a try pair says nothing about an outage, and an attempt pair nothing about a fault."""
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))

    # The last attempt, with a quick try left: the outage exits 75, and nothing runs it again.
    attempt(4)
    quick_try(1)
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        assert (
            _wake_once(monkeypatch, _agent(tmp_path / "outage", RaisingProvider(_down())))
            == EX_TEMPFAIL
        )
    (wake_failed,) = _lines(caplog, "wake failed")
    assert wake_failed.levelno == logging.ERROR

    # An early attempt, on the last try: the fault exits 1, and nothing runs it again.
    caplog.clear()
    attempt(1)
    quick_try(3)
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        assert (
            _wake_once(monkeypatch, _agent(tmp_path / "fault", RaisingProvider(_auth_failure())))
            == 1
        )
    (wake_failed,) = _lines(caplog, "wake failed")
    assert wake_failed.levelno == logging.ERROR


def test_a_wake_that_could_not_start_says_why_once_at_warning(monkeypatch, quick_try, caplog):
    """No `wake end` was written, so the error is said here, or the one line saying it is lost."""
    quick_try(1)

    def fails(cls, **_):
        raise BaseCradleError("sign-in refused")

    monkeypatch.setattr(wake_module.WakeAgent, "from_env", classmethod(fails))
    args = argparse.Namespace(timeline=TIMELINE_UUID, message=None, event=None, asset=None)
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        stopped, code = wake_module._wake_once(args)

    assert (stopped, code) == (None, 1)
    assert _errors(caplog) == []
    (said,) = [r for r in caplog.records if "could not start" in r.getMessage()]
    assert said.levelno == logging.WARNING and "sign-in refused" in said.getMessage()


def test_a_deleted_timeline_is_still_skipped_with_a_try_left(monkeypatch, quick_try, caplog):
    """It exits `0` and is never run again, so a try left changes nothing about how it ends."""
    quick_try(1)

    def gone(cls, **_):
        raise wake_module.StaleTimelineError(TIMELINE_UUID)

    monkeypatch.setattr(wake_module.WakeAgent, "from_env", classmethod(gone))
    args = argparse.Namespace(timeline=TIMELINE_UUID, message=None, event=None, asset=None)
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        assert wake_module._wake_once(args) == (None, 0)

    assert len(_lines(caplog, "wake skipped")) == 1
    assert not any("could not start" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(("number", "level"), [(1, logging.WARNING), (3, logging.ERROR)])
def test_an_uncaught_exception_is_a_warning_while_a_try_follows(quick_try, caplog, number, level):
    """Python exits `1` on it too, so the router's next try is coming, until the last one."""
    from basecradle_harness import _journal

    quick_try(number)
    try:
        raise RuntimeError("a harness defect")
    except RuntimeError as error:
        with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
            _journal._uncaught(RuntimeError, error, error.__traceback__)

    (report,) = [r for r in caplog.records if "nothing caught" in r.getMessage()]
    assert report.levelno == level and report.exc_info is not None


class _Crashes:
    """A brain that raises an exception outside the provider taxonomy: a defect, by definition."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.model = "gpt-4o"

    def chat(self, messages, tools=None):
        raise self.error


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (RuntimeError("a harness defect"), 'error="a harness defect"'),
        (RuntimeError(), "error=RuntimeError"),
    ],
    ids=["with_text", "without_text"],
)
def test_a_crash_nothing_catches_is_deferred_on_its_wake_end_too(
    platform, tmp_path, monkeypatch, quick_try, caplog, error, said
):
    """An exception `_wake_once` does not catch still exits `1`, so the router's next try is coming;
    the wake's own bookend says so, and names the fault even when it carries no text."""
    quick_try(1)
    serve_messages(platform, page(message(uuid=M0, body="are you there?")))
    agent = _agent(tmp_path, CountingProvider())
    agent.harness.engine.provider = _Crashes(error)

    with (
        caplog.at_level(logging.DEBUG, logger="basecradle_harness"),
        pytest.raises(RuntimeError),
    ):
        _wake_once(monkeypatch, agent)

    assert _errors(caplog) == []
    (end,) = _lines(caplog, "wake end ")
    line = plain(end.getMessage())
    assert "outcome=deferred" in line and said in line
