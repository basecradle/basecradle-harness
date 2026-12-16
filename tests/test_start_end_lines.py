"""Every model call and every tool use logs its start as well as its end (issue #1102).

The rules these pin are `docs/telemetry.md` → Starts and Ends: every start has its end with the same
``call``, one pair per attempt, an end that stands alone where nothing ran that the harness saw start,
and a start that never says what the work was asked to do. Each test reads the journal the way a
reader pairing starts with ends would: by ``call``.
"""

from __future__ import annotations

import logging
import re
import signal

import httpx
import pytest

from basecradle_harness import Message, Tool, ToolRegistry
from basecradle_harness._anthropic import AnthropicProvider
from basecradle_harness._engine import Engine
from basecradle_harness._exceptions import ProviderServerError
from basecradle_harness._mcp import McpTool
from basecradle_harness._observability import (
    MEMORY,
    in_wake,
    llm_attempt,
    log_llm_call,
    log_server_tool,
    new_call,
    tool_use,
)
from basecradle_harness._rerank import MemPalaceReranker
from basecradle_harness._stop import WakeStopped
from tests.conftest import CHAT_URL, completion, plain, wire_tool_call
from tests.test_anthropic import MESSAGES, reply
from tests.test_rerank import CHAT_URL as RERANK_CHAT
from tests.test_rerank import completion as rerank_completion
from tests.test_rerank import hits, picks, reranker

TIMELINE = "019a4e2c-7b1d-7f3e-9c2a-5d8e1f6a3b40"
_HEAD = re.compile(r"^(llm|tool) (start|end) ")
_CALL = re.compile(r" call=(\d+)(?: |$)")


def _journal(caplog) -> list[tuple[str, str, str, int, str]]:
    """``(kind, half, call, level, line)`` for every start and end line, in order."""
    out = []
    for record in caplog.records:
        line = plain(record.getMessage())
        head = _HEAD.match(line)
        if head:
            call = _CALL.search(line)
            assert call, f"a {head[0].strip()} line with no call=: {line}"
            out.append((head[1], head[2], call[1], record.levelno, line))
    return out


def _pairs(journal, kind: str) -> list[tuple[str, str]]:
    """``(start, end)`` lines of every `kind` unit of work that started, matched by `call`.

    Each start has exactly one end, after it, with its `call`; the one sanctioned second end (the
    decision after an unreadable answer's billed line) does not occur in these scenarios.
    """
    starts = [(c, line) for k, h, c, _, line in journal if k == kind and h == "start"]
    pairs = []
    for call, start in starts:
        ends = [
            line
            for k, h, c, _, line in journal
            if k == kind and h == "end" and c == call and " error=" not in _fields_after_head(line)
        ]
        assert len(ends) == 1, f"call={call} has {len(ends)} ends: {ends}"
        assert journal.index(next(j for j in journal if j[4] == start)) < journal.index(
            next(j for j in journal if j[4] == ends[0])
        ), "an end before its start"
        pairs.append((start, ends[0]))
    return pairs


def _fields_after_head(line: str) -> str:
    """The line past its head, so a WARNING companion (``tool end name=… error=…``, no outcome) is
    told from the end it accompanies, which always carries ``outcome``."""
    return "" if " outcome=" in line else line


def _alone(journal, kind: str) -> list[str]:
    """The ends of `kind` whose `call` no start carries."""
    started = {c for k, h, c, _, _ in journal if k == kind and h == "start"}
    return [line for k, h, c, _, line in journal if k == kind and h == "end" and c not in started]


# --- model calls -----------------------------------------------------------------------------------


def test_a_normal_call_is_one_start_and_one_end_with_the_same_call(router, provider, caplog):
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="Hi.")))
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        provider.chat([Message.user("hello")])

    journal = _journal(caplog)
    ((start, end),) = _pairs(journal, "llm")
    assert start.startswith("llm start provider=openai purpose=main model=gpt-4o ")
    assert end.startswith("llm end provider=openai ") and " outcome=ok " in end
    assert not _alone(journal, "llm")


def test_a_retried_call_is_a_pair_per_attempt_each_with_its_own_call(router, provider, caplog):
    router.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(503, json={"error": {"message": "busy"}}),
            httpx.Response(200, json=completion(content="Hi.")),
        ]
    )
    engine = Engine(provider, ToolRegistry(), response_retries=2, sleep=lambda _s: None)
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        engine.run([Message.user("hello")])

    journal = _journal(caplog)
    (first, second) = _pairs(journal, "llm")
    assert " outcome=retrying " in first[1] and " outcome=ok " in second[1]
    assert _CALL.search(first[0])[1] != _CALL.search(second[0])[1]
    # The order a reader sees: start, retrying end, then the next attempt's start.
    halves = [(h, c) for k, h, c, _, _ in journal if k == "llm"]
    first_call, second_call = _CALL.search(first[0])[1], _CALL.search(second[0])[1]
    assert halves == [
        ("start", first_call),
        ("end", first_call),
        ("start", second_call),
        ("end", second_call),
    ]
    assert not _alone(journal, "llm")


def test_a_failed_call_ends_each_attempt_and_the_give_up_ends_the_last(router, provider, caplog):
    router.post(CHAT_URL).mock(return_value=httpx.Response(503, json={"error": {"message": "x"}}))
    engine = Engine(provider, ToolRegistry(), response_retries=1, sleep=lambda _s: None)
    with (
        caplog.at_level(logging.INFO, logger="basecradle_harness"),
        pytest.raises(ProviderServerError),
    ):
        engine.run([Message.user("hello")])

    journal = _journal(caplog)
    (first, last) = _pairs(journal, "llm")
    assert " outcome=retrying " in first[1]
    assert " outcome=failed " in last[1] and " attempt=2/2 " in last[1]
    assert not _alone(journal, "llm")


def test_a_refused_call_is_one_pair_ending_on_the_refusal(caplog):
    adapter = AnthropicProvider(
        "claude-haiku-5-5", api_key="sk-ant-0123456789abcdef", max_tokens=64
    )
    import respx

    with (
        respx.mock(assert_all_called=True) as router,
        caplog.at_level(logging.INFO, logger="basecradle_harness"),
    ):
        router.post(MESSAGES).mock(
            return_value=reply(
                stop_reason="refusal",
                stop_details={"type": "refusal", "category": "cyber", "explanation": "No."},
            )
        )
        adapter.chat([Message.user("…")])
    adapter.close()

    journal = _journal(caplog)
    ((start, end),) = _pairs(journal, "llm")
    assert start.startswith("llm start provider=anthropic ")
    assert " outcome=refused " in end
    assert not _alone(journal, "llm")


def test_a_call_refused_before_it_ran_is_an_end_that_stands_alone(router, caplog):
    """A second model with no key never reaches a vendor, so nothing started (rule 4)."""
    dead = MemPalaceReranker(model="z-ai/glm-5.3-flash", fault="config:missing_api_key")
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        dead.rerank("q", hits(3), 2, surface="turn0")
    assert not router.calls  # nothing was sent

    journal = _journal(caplog)
    assert not _pairs(journal, "llm")
    (alone,) = _alone(journal, "llm")
    assert " outcome=failed reason=config:missing_api_key " in alone


def test_a_memory_call_starts_and_ends_under_its_own_purpose(router, caplog):
    router.post(RERANK_CHAT).mock(
        return_value=httpx.Response(200, json=rerank_completion(picks(1, 2)))
    )
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        reranker().rerank("q", hits(3), 2, surface="turn0")

    ((start, end),) = _pairs(_journal(caplog), "llm")
    assert " purpose=memory kind=rerank " in start and " purpose=memory kind=rerank " in end


def test_a_memory_call_that_raises_outside_the_taxonomy_ends_once(router, caplog, monkeypatch):
    """A defect inside a rerank attempt is ended by the reranker's one ``internal`` line.

    The boundary that keeps the fault out of the wake writes the line, and it takes the call the
    exception carried out of the attempt, so one attempt has one end and none stands alone.
    """
    from basecradle_harness import _rerank

    router.post(RERANK_CHAT).mock(
        return_value=httpx.Response(200, json=rerank_completion(picks(1, 2)))
    )

    def defect(_data):
        raise RuntimeError("defect")

    monkeypatch.setattr(_rerank, "_require_an_answer", defect)
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        assert reranker().rerank("q", hits(3), 2, surface="turn0") == hits(3)[:2]
    journal = _journal(caplog)
    ((_start, end),) = _pairs(journal, "llm")
    assert " outcome=failed " in end and " reason=internal " in end
    assert not _alone(journal, "llm")


def test_a_call_cut_off_by_a_stop_is_ended_by_the_stop(caplog):
    """The stop is a `BaseException`, so nothing above reads it as a fault, and the scope writes
    the end on the way out; the real-process proof is `test_stop.py`'s."""
    with (
        caplog.at_level(logging.INFO, logger="basecradle_harness"),
        in_wake(TIMELINE),
        pytest.raises(WakeStopped),
        llm_attempt(provider="openai", model="gpt-4o"),
    ):
        raise WakeStopped(signal.SIGTERM)

    journal = _journal(caplog)
    ((start, end),) = _pairs(journal, "llm")
    assert f" timeline={TIMELINE} " in start and f" timeline={TIMELINE} " in end
    assert " outcome=failed reason=stopped " in end
    assert next(lvl for k, h, _, lvl, _ in journal if h == "end") == logging.WARNING


def test_an_exception_leaving_an_attempt_carries_its_call_to_the_decision(caplog):
    """The caller's decision line ends the attempt: the exception carries the attempt's call, and
    `_retry.diagnostics` hands it to the line the way every caller's give-up reads it."""
    from basecradle_harness._retry import diagnostics

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        with (
            pytest.raises(ProviderServerError) as raised,
            llm_attempt(provider="openai", model="gpt-4o") as call,
        ):
            raise ProviderServerError("busy", status_code=503)
        assert raised.value.llm_call == call
        log_llm_call(
            provider="openai",
            model="gpt-4o",
            seconds=None,
            outcome="failed",
            reason="server_error",
            extra=diagnostics(raised.value),
        )
    ((_start, end),) = _pairs(_journal(caplog), "llm")
    assert " outcome=failed reason=server_error " in end


def test_an_end_inside_an_attempt_takes_its_call_and_a_second_attempt_takes_a_new_one(caplog):
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        for _ in range(2):
            with llm_attempt(provider="xai", model="grok-4.3", purpose=MEMORY, kind="rerank"):
                log_llm_call(provider="xai", model="grok-4.3", seconds=1.0, purpose=MEMORY)
    pairs = _pairs(_journal(caplog), "llm")
    assert len(pairs) == 2
    assert len({_CALL.search(start)[1] for start, _ in pairs}) == 2


def test_a_call_id_is_short_and_unique_within_a_process():
    ids = [new_call() for _ in range(1000)]
    assert len(set(ids)) == 1000
    assert all(re.fullmatch(r"\d+", i) and len(i) <= 12 for i in ids)


# --- tool uses -------------------------------------------------------------------------------------


class _Echo(Tool):
    name = "echo"
    description = "Echo."
    parameters = {"type": "object", "properties": {"text": {"type": "string"}}}

    def run(self, text: str = "") -> str:
        return text


class _Raises(Tool):
    name = "explode"
    description = "Raise."
    parameters = {"type": "object", "properties": {}}

    def run(self) -> str:
        raise RuntimeError("the gears jammed")


class _Stopped(Tool):
    name = "slow"
    description = "Interrupted."
    parameters = {"type": "object", "properties": {}}

    def run(self) -> str:
        raise WakeStopped(signal.SIGTERM)


def _engine(*tools: Tool) -> Engine:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return Engine(provider=None, tools=registry)


def test_a_tool_use_is_one_start_and_one_end_with_the_same_call(caplog):
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _engine(_Echo())._run_tool("echo", {"text": "hi"})

    journal = _journal(caplog)
    ((start, end),) = _pairs(journal, "tool")
    assert start.startswith("tool start name=echo executor=harness ")
    assert end.startswith("tool end name=echo executor=harness ") and " outcome=ok " in end


def test_a_start_line_never_carries_what_the_tool_was_asked_to_do(caplog):
    """Rule 5: the name, never the command, arguments, URL, query or prompt."""
    secret = "rm -rf /home/nova/do-not-log-this"
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _engine(_Echo())._run_tool("echo", {"text": secret})

    (start,) = [line for k, h, _, _, line in _journal(caplog) if h == "start"]
    assert secret not in start and "do-not-log-this" not in start and "text=" not in start
    assert re.fullmatch(r"tool start name=echo executor=harness call=\d+", start)


def test_a_tool_that_raises_ends_in_error_and_its_warning_shares_the_call(caplog):
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _engine(_Raises())._run_tool("explode", {})

    journal = _journal(caplog)
    starts = [(c, line) for k, h, c, _, line in journal if h == "start"]
    ((call, _start),) = starts
    ends = [(lvl, line) for k, h, c, lvl, line in journal if h == "end" and c == call]
    (info, warning) = ends
    assert info[0] == logging.INFO and " outcome=error reason=exception " in info[1]
    assert warning[0] == logging.WARNING and "the gears jammed" in warning[1]
    assert warning[1].startswith("tool end name=explode error=")


def test_a_tool_stopped_mid_run_is_ended_by_the_stop(caplog):
    with caplog.at_level(logging.INFO, logger="basecradle_harness"), pytest.raises(WakeStopped):
        _engine(_Stopped())._run_tool("slow", {})

    ((_start, end),) = _pairs(_journal(caplog), "tool")
    assert " outcome=error reason=stopped " in end and "error=" not in end


def test_a_refused_tool_call_is_an_end_that_stands_alone(caplog):
    """Refused before it ran (rule 4): an unknown name, unusable arguments."""
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        engine = _engine(_Echo())
        engine._run_tool("no_such_tool", {})
        engine._run_tool("echo", {"txet": "misspelled"})

    journal = _journal(caplog)
    assert not _pairs(journal, "tool")
    alone = [line for line in _alone(journal, "tool") if " outcome=" in line]
    assert [re.search(r" reason=(\S+)", line)[1] for line in alone] == [
        "unknown_tool",
        "invalid_arguments",
    ]


def test_an_mcp_tool_starts_and_ends_under_its_executor(caplog):
    from types import SimpleNamespace

    tool = McpTool(
        server="browser",
        remote_name="click",
        description="",
        parameters={},
        client=SimpleNamespace(
            workdir=None,
            call_tool=lambda name, args: {"content": [{"type": "text", "text": "ok"}]},
        ),
    )
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _engine(tool)._run_tool(tool.name, {"selector": "#go"})

    ((start, end),) = _pairs(_journal(caplog), "tool")
    assert f"tool start name={tool.name} executor=mcp " in start + " "
    assert " executor=mcp " in end and " outcome=ok " in end
    assert "#go" not in start


def test_a_vendor_run_tool_is_an_end_that_stands_alone_with_its_own_call(caplog):
    with (
        caplog.at_level(logging.INFO, logger="basecradle_harness"),
        llm_attempt(provider="anthropic", model="claude-haiku-5-5") as call,
    ):
        log_server_tool(
            name="web_search",
            provider="anthropic",
            model="claude-haiku-5-5",
            count=1,
            generation_id="msg_01StartEndSearch",
        )
        log_llm_call(provider="anthropic", model="claude-haiku-5-5", seconds=1.0)

    journal = _journal(caplog)
    (alone,) = _alone(journal, "tool")
    assert " executor=server " in alone and f" call={call} " not in alone
    ((_, end),) = _pairs(journal, "llm")  # the server tool never took the attempt's call
    assert f" call={call}" in end


def test_a_tool_run_inside_a_wake_step_carries_the_step_on_both_halves(router, provider, caplog):
    router.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(
                200,
                json=completion(
                    tool_calls=[wire_tool_call(id="call_1", name="echo", arguments='{"text":"x"}')],
                    finish_reason="tool_calls",
                ),
            ),
            httpx.Response(200, json=completion(content="done")),
        ]
    )
    registry = ToolRegistry()
    registry.register(_Echo())
    with caplog.at_level(logging.INFO, logger="basecradle_harness"), in_wake(TIMELINE):
        Engine(provider, registry).run([Message.user("go")])

    journal = _journal(caplog)
    ((start, end),) = _pairs(journal, "tool")
    for line in (start, end):
        assert f" timeline={TIMELINE} " in line and re.search(r" step=1/\d+ call=", line), line
    assert len(_pairs(journal, "llm")) == 2


def test_tool_use_writes_an_end_for_an_exception_nothing_else_ended(caplog):
    """The scope's own guarantee, outside the engine: leave it by raising and the end is written."""
    with (
        caplog.at_level(logging.INFO, logger="basecradle_harness"),
        pytest.raises(ValueError),
        tool_use(name="echo", executor="harness"),
    ):
        raise ValueError("no")
    ((_, end),) = _pairs(_journal(caplog), "tool")
    assert " outcome=error reason=exception " in end
