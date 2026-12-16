"""One refused tool call, repeated, stops being run (issue #1038).

The live failure: on 2026-11-28 a model called ``tasks`` with ``action=create`` and no
``instructions`` 43 times in one turn, was refused 43 times with the same words, and burned the turn
to its step cap on a context of more than 300,000 tokens. These pin what replaced it: after
`_repeats.LIMIT` identical refusals in a row the identical call is not run, the model is told so in
words that are not the error it stopped hearing, the turn goes on, every call that differs is still
run, and each refused repeat writes a ``tool`` line with ``reason=repeated_refusal``.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from basecradle_harness import Engine, Message, Tool, ToolCall, ToolRegistry
from basecradle_harness._observability import tool_failed
from basecradle_harness._repeats import LIMIT, REASON, Repeats, notice
from basecradle_harness._retry import RETRYABLE_REASONS
from basecradle_harness._tasks import TasksTool
from tests.conftest import before_call

#: The tasks tool's own refusal, word for word, as the incident's 43 results carried it.
REFUSED = "Error: 'create' needs both 'instructions' and 'activate_at'."

#: The incident's call: a create with no instructions.
BAD = {"action": "create", "activate_at": "2026-11-29T09:00:00Z"}
GOOD = {"action": "create", "instructions": "@nova check in", "activate_at": "2026-11-29T09:00:00Z"}


class ScriptedProvider:
    """Replays a fixed list of assistant turns, one per call."""

    def __init__(self, *replies: Message) -> None:
        self._replies = list(replies)

    def chat(self, messages, tools=None):
        return self._replies.pop(0)


class Schedule(Tool):
    """The `tasks` tool's shape, refusing a create without instructions the way `tasks` does."""

    name = "schedule"
    description = "Schedule a task."
    parameters = TasksTool.parameters

    def __init__(self) -> None:
        self.ran: list[dict] = []

    def run(self, action, uuid=None, instructions=None, activate_at=None, timeline=None):
        self.ran.append({"instructions": instructions, "activate_at": activate_at})
        if action == "create" and not (instructions and activate_at):
            return tool_failed(REFUSED, reason="invalid_arguments")
        return "Scheduled a task."


class Flaky(Tool):
    """A tool whose failure text changes on every call, as a vendor error carrying an id does."""

    name = "flaky"
    description = "Fail differently."

    def __init__(self) -> None:
        self.calls = 0

    def run(self):
        self.calls += 1
        raise RuntimeError(f"upstream refused request req-{self.calls:04d}")


def _step(*calls: tuple[str, dict]) -> Message:
    return Message.assistant(
        tool_calls=[
            ToolCall(id=f"c{n}", name=name, arguments=dict(arguments))
            for n, (name, arguments) in enumerate(calls, 1)
        ]
    )


def _engine(*steps: Message, tools: tuple[Tool, ...]) -> Engine:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return Engine(ScriptedProvider(*steps, Message.assistant(content="done")), registry)


def _results(history: list[Message]) -> list[str]:
    return [m.content for m in history if m.role == "tool"]


def _tool_lines(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "INFO" and r.getMessage().startswith("tool end ")
    ]


# --- the incident, through the engine -----------------------------------------------------------


def test_a_repeated_refused_call_stops_running_the_model_is_told_and_the_turn_goes_on(caplog):
    """The DoD's first test: six identical malformed calls, one per step, then a corrected one."""
    tool = Schedule()
    steps = [_step(("schedule", BAD)) for _ in range(6)] + [_step(("schedule", GOOD))]
    history = [Message.user("arm your next check-in")]

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        final = _engine(*steps, tools=(tool,)).run(history)

    results = _results(history)
    # The first LIMIT ran and were refused by the tool, in its own words.
    assert results[:LIMIT] == [REFUSED] * LIMIT
    # The rest of the identical calls never reached the tool, and were told why instead.
    assert results[LIMIT:6] == [notice("schedule", LIMIT)] * (6 - LIMIT)
    # The turn went on: the corrected call ran, and the model finished in its own words.
    assert results[6] == "Scheduled a task."
    assert final.content == "done"
    assert tool.ran == [{"instructions": None, "activate_at": BAD["activate_at"]}] * LIMIT + [
        {"instructions": GOOD["instructions"], "activate_at": GOOD["activate_at"]}
    ]

    lines = _tool_lines(caplog)
    assert [before_call(line).rsplit(" reason=", 1)[-1] for line in lines[:6]] == (
        ["invalid_arguments"] * LIMIT + [REASON] * (6 - LIMIT)
    )
    assert all(
        line.startswith("tool end name=schedule executor=harness ") and "outcome=error" in line
        for line in lines[:6]
    )
    assert "outcome=ok" in lines[6] and "reason=" not in lines[6]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    refused = 'tool end name=schedule error="the same call was refused the same way in a row too often; not run"'
    assert [before_call(w) for w in warnings[LIMIT:6]] == [refused] * (6 - LIMIT)


def test_identical_calls_in_one_step_are_counted_in_dispatch_order():
    """A model emitting the same broken call five times in one reply: three run, two do not."""
    tool = Schedule()
    history = [Message.user("go")]
    _engine(_step(*[("schedule", BAD)] * 5), tools=(tool,)).run(history)

    assert _results(history) == [REFUSED] * LIMIT + [notice("schedule", LIMIT)] * 2
    assert len(tool.ran) == LIMIT


def test_the_same_arguments_in_another_key_order_are_the_same_call():
    tool = Schedule()
    reordered = dict(reversed(list(BAD.items())))
    assert list(reordered) != list(BAD)
    history = [Message.user("go")]
    _engine(
        *[_step(("schedule", args)) for args in (BAD, reordered, BAD, reordered)], tools=(tool,)
    ).run(history)

    assert _results(history)[-1] == notice("schedule", LIMIT)
    assert len(tool.ran) == LIMIT


def test_an_engine_refusal_repeated_is_stopped_too():
    """Every refusal is one class here: a name that does not exist, called again and again."""
    history = [Message.user("go")]
    _engine(*[_step(("no_such_tool", {})) for _ in range(LIMIT + 1)], tools=(Schedule(),)).run(
        history
    )

    results = _results(history)
    assert results[:LIMIT] == ["Error: no tool named 'no_such_tool'."] * LIMIT
    assert results[LIMIT] == notice("no_such_tool", LIMIT)


# --- what is never stopped ----------------------------------------------------------------------


def test_a_call_that_differs_is_always_run():
    """A model correcting itself, one wrong guess at a time, is never stopped."""
    tool = Schedule()
    guesses = [{**BAD, "activate_at": f"2026-11-29T0{n}:00:00Z"} for n in range(6)]
    history = [Message.user("go")]
    _engine(*[_step(("schedule", g)) for g in guesses], tools=(tool,)).run(history)

    assert _results(history) == [REFUSED] * 6
    assert len(tool.ran) == 6


def test_any_other_call_ends_the_streak():
    """In a row means in a row: another call between them, and the broken one is judged fresh."""
    tool = Schedule()
    steps = [_step(("schedule", BAD)) for _ in range(LIMIT)]
    steps += [_step(("schedule", GOOD)), _step(("schedule", BAD))]
    history = [Message.user("go")]
    _engine(*steps, tools=(tool,)).run(history)

    assert _results(history) == [REFUSED] * LIMIT + ["Scheduled a task.", REFUSED]
    assert len(tool.ran) == LIMIT + 2


def test_a_failure_whose_words_change_never_forms_a_streak():
    """Identical words for identical arguments is what says a call cannot come out differently."""
    tool = Flaky()
    history = [Message.user("go")]
    _engine(*[_step(("flaky", {})) for _ in range(LIMIT + 2)], tools=(tool,)).run(history)

    assert tool.calls == LIMIT + 2
    assert all(result.startswith("Error running 'flaky'") for result in _results(history))


def test_the_streak_is_the_turns_and_a_new_turn_starts_fresh():
    tool = Schedule()
    steps = [_step(("schedule", BAD)) for _ in range(LIMIT)]
    replies = [*steps, Message.assistant(content="first done"), _step(("schedule", BAD))]
    registry = ToolRegistry()
    registry.register(tool)
    engine = Engine(ScriptedProvider(*replies, Message.assistant(content="done")), registry)

    engine.run([Message.user("first")])
    second = [Message.user("second")]
    engine.run(second)

    assert _results(second) == [REFUSED]
    assert len(tool.ran) == LIMIT + 1


def test_the_recoverys_re_issue_never_reads_a_streak():
    """`run_tool` repairs a dead wake's transcript; it is not a turn, and nothing stops it."""
    tool = Schedule()
    engine = _engine(tools=(tool,))

    assert [engine.run_tool("schedule", BAD) for _ in range(LIMIT + 2)] == [REFUSED] * (LIMIT + 2)
    assert len(tool.ran) == LIMIT + 2


# --- the streak itself --------------------------------------------------------------------------


def test_a_success_of_the_same_call_ends_the_streak():
    repeats = Repeats()
    for _ in range(LIMIT - 1):
        repeats.record("t", {"a": 1}, "platform_error", "Error: busy.")
    repeats.record("t", {"a": 1}, None, "done")
    for _ in range(LIMIT - 1):
        repeats.record("t", {"a": 1}, "platform_error", "Error: busy.")

    assert repeats.refusal("t", {"a": 1}) is None


def test_the_same_words_under_another_reason_are_another_outcome():
    repeats = Repeats()
    repeats.record("t", {}, "platform_error", "Error: no.")
    repeats.record("t", {}, "invalid_arguments", "Error: no.")
    repeats.record("t", {}, "platform_error", "Error: no.")

    assert repeats.refusal("t", {}) is None


def test_only_the_streaks_own_call_is_refused():
    repeats = Repeats()
    for _ in range(LIMIT):
        repeats.record("t", {"a": 1}, "invalid_arguments", "Error: no.")

    assert repeats.refusal("t", {"a": 1}) == notice("t", LIMIT)
    assert repeats.refusal("t", {"a": 2}) is None
    assert repeats.refusal("u", {"a": 1}) is None


@pytest.mark.parametrize(
    "arguments",
    [
        "not an object",
        None,
        {"nested": {"b": [1, {"c": 2}], "a": "ü"}},
        {"lone": "\ud800"},
    ],
)
def test_any_arguments_a_model_can_send_have_a_digest(arguments):
    repeats = Repeats()
    for _ in range(LIMIT):
        repeats.record("t", arguments, "invalid_arguments", "Error: no.")

    assert repeats.refusal("t", arguments) == notice("t", LIMIT)


def _deep(depth: int) -> dict:
    value: dict = {}
    for _ in range(depth):
        value = {"a": value}
    return value


def _looped() -> dict:
    value: dict = {}
    value["self"] = value
    return value


@pytest.mark.parametrize(
    "arguments",
    [
        {1: "a", "b": 2},  # keys JSON cannot sort
        _looped(),
        _deep(100_000),  # past the recursion limit: this runs outside the dispatch's error net
    ],
    ids=["unsortable", "looped", "too-deep"],
)
def test_arguments_with_no_canonical_form_are_never_refused_and_never_raise(arguments):
    repeats = Repeats()
    for _ in range(LIMIT + 1):
        repeats.record("t", arguments, "invalid_arguments", "Error: no.")

    assert repeats.refusal("t", arguments) is None


def test_a_transient_fault_never_forms_a_streak():
    """A rate limit or a vendor's 5xx can clear with nothing else changing; it is not a refusal."""
    repeats = Repeats()
    for reason in sorted(RETRYABLE_REASONS):
        for _ in range(LIMIT + 1):
            repeats.record("t", {}, reason, "Error: try later.")
        assert repeats.refusal("t", {}) is None


def test_a_transient_fault_ends_a_streak_of_refusals():
    repeats = Repeats()
    for _ in range(LIMIT - 1):
        repeats.record("t", {}, "invalid_arguments", "Error: no.")
    repeats.record("t", {}, "server_error", "Error: no.")
    repeats.record("t", {}, "invalid_arguments", "Error: no.")

    assert repeats.refusal("t", {}) is None


class Remote(Schedule):
    """`Schedule` as an MCP server's tool would be: the server runs it."""

    name = "remote"
    executor = "mcp"


def test_a_refused_repeat_is_logged_under_the_executor_its_refusals_named(caplog):
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        _engine(*[_step(("remote", BAD)) for _ in range(LIMIT + 1)], tools=(Remote(),)).run(
            [Message.user("go")]
        )

    lines = _tool_lines(caplog)
    assert all(line.startswith("tool end name=remote executor=mcp ") for line in lines)
    assert before_call(lines[LIMIT]).endswith(f" reason={REASON}")


# --- the words and the line ---------------------------------------------------------------------


def test_the_notice_says_what_happened_and_what_to_do_without_repeating_the_error():
    text = notice("schedule", LIMIT)

    assert text.startswith("Error: 'schedule' was not run, and nothing was sent.")
    assert f"refused {LIMIT} times in a row" in text
    assert "will not be run again in this turn" in text
    assert "`messages`" in text
    assert REFUSED not in text


def test_the_reason_is_in_the_telemetry_contract():
    """The `tool` line's reason vocabulary lives in the contract; a new slug lands there first."""
    contract = (Path(__file__).parents[1] / "docs" / "telemetry.md").read_text()
    (row,) = [
        line
        for line in contract.splitlines()
        if line.startswith("| `reason` | Why it was not `ok`")
    ]

    assert re.search(rf"`{REASON}` \(", row)
