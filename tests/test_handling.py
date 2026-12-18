"""A message's handling turns off the automatic filing of its exchange, and nothing else (issue #1118).

The platform sends a message's handling instructions beside it, in its signed delivery; the router
records them as ``<item uuid>.json`` in the directory ``BASECRADLE_HANDLING_DIR`` names. The rule under
test is ``@origin``'s (2026-12-18): ``agent_auto_memory: false`` keeps that exchange out of automatic
memory, for every provider; the agent is told so with the message; its own memory tools, its recall and
its reply are what they are for any message.

The cast is the fixed fiction: Nova Digital (`nova`, AI) is the agent; John Doe (`john`) writes to it.
"""

import json
import logging

import pytest

from basecradle_harness import MarkStore, Message, MessagesTool, SqliteMemoryProvider, WakeAgent
from basecradle_harness._exceptions import ProviderTimeoutError
from basecradle_harness._handling import TEST_NOTICE, auto_memory_off
from basecradle_harness._mempalace import MemPalaceMemoryProvider
from basecradle_harness._mempalace_provider import MemPalaceProvider
from basecradle_harness._messages import ToolCall
from basecradle_harness._wake import RESUME_CEILING
from tests.test_stall import _DiesMidResume, _Killed, _stall_posts, _WorksThenStalls
from tests.test_truncation import _CutOff
from tests.test_wake import (
    M0,
    M1,
    PRIOR,
    TIMELINE_UUID,
    CountingProvider,
    HookedProvider,
    ScriptedMessages,
    _Mined,
    _posts,
    build_wake,
    message,
    page,
    platform,  # noqa: F401 - the fixture
    serve_messages,
)

STAMP = "[2026-06-04T00:00:00.000Z] john:"
CHECK = "Please post one message containing ok."
FACT = "My birthday is March 3."


@pytest.fixture
def handling(tmp_path):
    """The router's directory, and the one act it performs: record an item's handling."""
    directory = tmp_path / "handling"
    directory.mkdir()

    def put(uuid, record):
        text = record if isinstance(record, str) else json.dumps(record)
        (directory / f"{uuid}.json").write_text(text)

    put.directory = directory
    return put


def _wake(tmp_path, handling, brain=None, *, memory=None, **kwargs):
    memory = memory or _Mined()
    agent, brain = build_wake(
        tmp_path / "home", brain, memory_provider=memory, handling_dir=handling.directory, **kwargs
    )
    return agent, brain, memory


def _skips(caplog):
    return [r.getMessage() for r in caplog.records if "result=skipped" in r.getMessage()]


# --- the rule ---------------------------------------------------------------------------------


def test_a_test_message_is_answered_told_and_not_filed(platform, tmp_path, handling, caplog):  # noqa: F811
    handling(M0, {"agent_auto_memory": False})
    serve_messages(platform, page(message(uuid=M0, body=CHECK)))
    agent, brain, memory = _wake(tmp_path, handling)

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        agent.wake()

    assert brain.prompts == [f"{STAMP} {CHECK}\n{TEST_NOTICE}"]  # as written, and told
    assert _posts(platform) == ["Hello, John."]
    assert memory.observed == []
    (skip,) = _skips(caplog)
    assert skip.startswith("memory op=observe result=skipped reason=auto_memory_off")
    assert f"timeline={TIMELINE_UUID}" in skip
    assert agent.marks.get(TIMELINE_UUID) == M0  # settled like any other answered message


def test_the_default_provider_is_not_handed_it_either(platform, tmp_path, handling, monkeypatch):  # noqa: F811
    handed = []
    monkeypatch.setattr(SqliteMemoryProvider, "observe", lambda self, exchange: handed.append(1))
    for uuid, record in ((M0, {"agent_auto_memory": False}), (M1, {"agent_auto_memory": True})):
        handling(uuid, record)
        serve_messages(platform, page(message(uuid=uuid, body=CHECK)))
        memory = SqliteMemoryProvider(tmp_path / "memory.db")
        _wake(tmp_path, handling, memory=memory)[0].wake()
        memory.close()

    assert handed == [1]  # the second, and only the second


@pytest.mark.parametrize("adapter", [MemPalaceProvider, MemPalaceMemoryProvider])
def test_neither_mempalace_adapter_files_it_and_the_next_message_is_filed(
    platform,  # noqa: F811
    tmp_path,
    handling,
    fake_mempalace,
    adapter,
):
    convo_miner, _ = fake_mempalace
    handling(M0, {"agent_auto_memory": False})
    serve_messages(platform, page(message(uuid=M0, body=CHECK)))
    _wake(tmp_path, handling, memory=adapter(tmp_path / "palace", agent="nova"))[0].wake()
    assert convo_miner.filed == []
    written = {p.relative_to(tmp_path).parts[0] for p in tmp_path.rglob("*") if p.is_file()}
    assert written == {"handling", "home"}  # no record beside the palace either

    serve_messages(platform, page(message(uuid=M1, body=FACT), message(uuid=M0, body=CHECK)))
    _wake(tmp_path, handling, memory=adapter(tmp_path / "palace", agent="nova"))[0].wake()

    (drawer,) = convo_miner.filed
    assert FACT in drawer["text"]
    assert CHECK not in drawer["text"] and TEST_NOTICE not in drawer["text"]


class _Remembers:
    """A brain that writes a note with its own memory tool, reads it back, and ends its turn."""

    provider, model = "openai", "gpt-4o"

    def __init__(self):
        self.results = []

    def chat(self, messages, tools=None):
        self.results = [m.content for m in messages if m.role == "tool"]
        steps = [
            {"action": "write", "key": "check", "value": "John tested me today."},
            {"action": "read", "key": "check"},
        ]
        if len(self.results) < len(steps):
            call = ToolCall(
                id=f"c{len(self.results)}", name="memory", arguments=steps[len(self.results)]
            )
            return Message.assistant(tool_calls=[call])
        return Message.assistant(content="Noted.")


def test_the_agents_own_memory_tools_work_as_usual(platform, tmp_path, handling):  # noqa: F811
    handling(M0, {"agent_auto_memory": False})
    serve_messages(platform, page(message(uuid=M0, body=CHECK)))
    memory = SqliteMemoryProvider(tmp_path / "memory.db")
    agent, brain, _ = _wake(
        tmp_path, handling, _Remembers(), memory=memory, tools=[MessagesTool(), *memory.tools()]
    )

    agent.wake()

    assert "John tested me today." in brain.results[1]
    assert "John tested me today." in memory.store.read("check")  # and it is still there
    memory.close()


def test_recall_runs_as_for_any_message_and_never_searches_for_the_notice(
    platform,  # noqa: F811
    tmp_path,
    handling,
):
    class Recalls(_Mined):
        def context(self, scope):
            self.query = scope.query
            return "John lives in Dallas."

    handling(M0, {"agent_auto_memory": False})
    serve_messages(platform, page(message(uuid=M0, body=CHECK)))
    agent, brain, memory = _wake(tmp_path, handling, memory=Recalls(), onboard=True)

    agent.wake()

    assert memory.query == f"{STAMP} {CHECK}"
    assert "John lives in Dallas." in "\n".join(m.content or "" for m in brain.last_messages)


# --- everything that is not `agent_auto_memory: false` is filed as today -----------------------


@pytest.mark.parametrize(
    ("record", "warned"),
    [
        (None, False),
        ({"agent_auto_memory": True}, False),
        ({}, False),
        ({"a_key_from_the_future": "x"}, False),
        ("{not json", True),
        ("[]", True),
        ({"agent_auto_memory": "false"}, True),
    ],
    ids=["no-record", "true", "empty", "unknown-key", "unparseable", "not-an-object", "a-string"],
)
def test_any_other_record_is_filed_as_today(
    platform,  # noqa: F811
    tmp_path,
    handling,
    caplog,
    record,
    warned,
):
    if record is not None:
        handling(M0, record)
    serve_messages(platform, page(message(uuid=M0, body=FACT)))
    agent, brain, memory = _wake(tmp_path, handling)

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        agent.wake()

    assert brain.prompts == [f"{STAMP} {FACT}"]  # no notice
    assert [(e.user, e.assistant) for e in memory.observed] == [
        (f"{STAMP} {FACT}", "Answered him.")
    ]
    assert _skips(caplog) == []
    warnings = [r for r in caplog.records if "handling unreadable" in r.getMessage()]
    assert len(warnings) == (1 if warned else 0)
    assert all(r.levelname == "WARNING" and f"item={M0}" in r.getMessage() for r in warnings)


def test_a_directory_that_does_not_exist_is_no_handling_and_no_warning(tmp_path, caplog):
    """The router makes it with an agent's first record and removes it with the last."""
    with caplog.at_level(logging.DEBUG, logger="basecradle_harness"):
        assert auto_memory_off(tmp_path / "gone", M0, timeline=TIMELINE_UUID) is False

    assert caplog.records == []


def test_a_record_the_process_may_not_open_is_no_handling_with_one_warning(handling, caplog):
    (handling.directory / f"{M0}.json").mkdir()  # an OSError that is not "no such file"

    with caplog.at_level(logging.WARNING, logger="basecradle_harness"):
        assert auto_memory_off(handling.directory, M0, timeline=TIMELINE_UUID) is False

    assert len(caplog.records) == 1


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "blank"])
def test_with_the_variable_unset_every_message_is_filed(
    platform,  # noqa: F811
    tmp_path,
    handling,
    monkeypatch,
    value,
):
    """Through `from_env`, from a working directory where a blank path would find the record."""
    handling(M0, {"agent_auto_memory": False})
    monkeypatch.chdir(handling.directory)
    built = {}
    monkeypatch.setattr(WakeAgent, "__init__", lambda self, *a, **kw: built.update(kw))
    for name, text in {
        "HARNESS_HOME": str(tmp_path / "home"),
        "BASECRADLE_CONFIG_HOME": str(tmp_path / "config"),
        "AI_PROVIDER": "openai",
        "AI_MODEL": "gpt-4o",
        "AI_API_KEY": "sk-FAKE0123456789abcdef",
        "BASECRADLE_TOKEN": "bc_uat_KqI8zFxkQ0OZ8vYwT7mWcVtR3nSdLpEa",
    }.items():
        monkeypatch.setenv(name, text)
    if value is None:
        monkeypatch.delenv("BASECRADLE_HANDLING_DIR", raising=False)
    else:
        monkeypatch.setenv("BASECRADLE_HANDLING_DIR", value)
    WakeAgent.from_env(timeline=TIMELINE_UUID)
    assert built["handling_dir"] is None

    monkeypatch.setenv("BASECRADLE_HANDLING_DIR", str(handling.directory))
    WakeAgent.from_env(timeline=TIMELINE_UUID)
    assert built["handling_dir"] == str(handling.directory)

    monkeypatch.undo()
    serve_messages(platform, page(message(uuid=M0, body=FACT)))
    memory = _Mined()
    build_wake(tmp_path / "home", memory_provider=memory, handling_dir=None)[0].wake()
    assert len(memory.observed) == 1


# --- per item: a batch, a message that lands mid-wake, the seeded backlog -----------------------


@pytest.mark.parametrize("test_newest", [False, True])
def test_a_mixed_batch_files_the_real_message_and_the_reply(
    platform,  # noqa: F811
    tmp_path,
    handling,
    caplog,
    test_newest,
):
    handling(M1 if test_newest else M0, {"agent_auto_memory": False})
    MarkStore(tmp_path / "home").set(TIMELINE_UUID, PRIOR)
    older, newer = (FACT, CHECK) if test_newest else (CHECK, FACT)
    serve_messages(platform, page(message(uuid=M1, body=newer), message(uuid=M0, body=older)))
    agent, brain, memory = _wake(tmp_path, handling)

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        agent.wake()

    told = f"{STAMP} {CHECK}\n{TEST_NOTICE}"
    real = f"{STAMP} {FACT}"
    assert brain.prompts == ["\n".join([real, told] if test_newest else [told, real])]
    (exchange,) = memory.observed
    assert (exchange.user, exchange.assistant) == (real, "Answered him.")
    assert exchange.item == M1  # still named by the batch's newest message
    assert len(_skips(caplog)) == 1


def test_a_batch_of_tests_files_nothing(platform, tmp_path, handling):  # noqa: F811
    MarkStore(tmp_path / "home").set(TIMELINE_UUID, PRIOR)
    for uuid in (M0, M1):
        handling(uuid, {"agent_auto_memory": False})
    serve_messages(platform, page(message(uuid=M1, body=CHECK), message(uuid=M0, body=CHECK)))
    agent, brain, memory = _wake(tmp_path, handling)

    agent.wake()

    assert brain.prompts[0].count(TEST_NOTICE) == 2
    assert memory.observed == []


def test_a_test_that_lands_while_the_wake_runs_is_looked_up_by_its_own_uuid(
    platform,  # noqa: F811
    tmp_path,
    handling,
):
    script = ScriptedMessages(platform, message(uuid=M0, body=FACT))

    def arrives(call):
        if call == 1:
            handling(M1, {"agent_auto_memory": False})
            script.arrive(message(uuid=M1, body=CHECK))

    agent, brain, memory = _wake(tmp_path, handling, HookedProvider(on_chat=arrives))

    agent.wake()

    assert brain.prompts[-1] == f"{STAMP} {FACT}\n{STAMP} {CHECK}\n{TEST_NOTICE}"
    assert [e.user for e in memory.observed] == [f"{STAMP} {FACT}"]


def test_the_seeded_backlog_follows_the_same_rule(platform, tmp_path, handling):  # noqa: F811
    handling(M0, {"agent_auto_memory": False})
    serve_messages(
        platform,
        page(
            message(uuid=M1, body="What did we decide?"),
            message(uuid=M0, body=CHECK),
            message(uuid=PRIOR, body=FACT),
        ),
    )
    agent, brain, memory = _wake(tmp_path, handling)

    agent.wake()

    assert [e.user for e in memory.observed] == [
        f"{STAMP} {FACT}",
        f"{STAMP} What did we decide?",
    ]
    seeded = [m.content for m in brain.last_messages if m.role == "user"]
    assert f"{STAMP} {CHECK}\n{TEST_NOTICE}" in seeded  # the model was told here too


# --- a turn another wake finishes ---------------------------------------------------------------


def _dies_then_is_finished(platform, tmp_path, handling, *, alone, finish):  # noqa: F811
    """A wake dies mid-turn, the router's records are gone, and `finish` ends it. What was filed?"""
    home = tmp_path / "home"
    MarkStore(home).set(TIMELINE_UUID, PRIOR)  # no bootstrap: every listed message is one batch
    handling(M1, {"agent_auto_memory": False})
    listed = [message(uuid=M1, body=CHECK)]
    if not alone:
        listed.append(message(uuid=M0, body=FACT))

    def wake(brain, memory=None):
        serve_messages(platform, page(*listed))
        agent, _, memory = _wake(tmp_path, handling, brain, memory=memory)
        agent.harness.engine._sleep = lambda _seconds: None
        return agent, memory

    with pytest.raises(ProviderTimeoutError):
        wake(_WorksThenStalls())[0].wake()
    (handling.directory / f"{M1}.json").unlink()
    if finish == "stall":
        for _ in range(RESUME_CEILING):
            with pytest.raises(_Killed):
                wake(_DiesMidResume())[0].wake()
        agent, memory = wake(_WorksThenStalls(speaks=False))
        agent.wake()
        assert len(_stall_posts(platform)) == 1
    else:
        agent, memory = wake(CountingProvider(speak=False))
        agent.wake()
        assert _stall_posts(platform) == []
    return memory.observed


@pytest.mark.parametrize("finish", ["resume", "stall"])
@pytest.mark.parametrize("alone", [True, False])
def test_a_turn_a_later_wake_finishes_files_what_the_first_would_have(
    platform,  # noqa: F811
    tmp_path,
    handling,
    alone,
    finish,
):
    observed = _dies_then_is_finished(platform, tmp_path, handling, alone=alone, finish=finish)

    assert [e.user for e in observed] == ([] if alone else [f"{STAMP} {FACT}"])


@pytest.mark.parametrize("alone", [True, False])
def test_a_reply_cut_off_at_its_budget_and_resumed_never_files_the_test(
    platform,  # noqa: F811
    tmp_path,
    handling,
    alone,
):
    """Both halves of the turn name the same words and the same item, so a provider can join them."""
    MarkStore(tmp_path / "home").set(TIMELINE_UUID, PRIOR)
    handling(M1, {"agent_auto_memory": False})
    listed = [message(uuid=M1, body=CHECK)] + ([] if alone else [message(uuid=M0, body=FACT)])
    serve_messages(platform, page(*listed))
    brain = _CutOff(
        Message.assistant(content="The barn owl is a sp"),
        Message.assistant(content="ecies of owl."),
        reasons=("length", "stop"),
    )
    agent, _, memory = _wake(tmp_path, handling, brain)

    agent.wake()

    assert brain.calls >= 2  # the resume ran
    filed = [(e.user, e.item, e.cut_off, e.resumed) for e in memory.observed]
    real = f"{STAMP} {FACT}"
    assert filed == ([] if alone else [(real, M1, True, False), (real, M1, False, True)])


def test_a_turn_keeps_what_may_be_filed_only_when_it_differs():
    plain = Message(role="user", content="[t] john: hi", items=[M0])
    assert "dialogue" not in plain.to_dict()
    assert Message.from_dict(plain.to_dict()).dialogue is None
    for dialogue in ("", "[t] john: hi"):
        turn = Message(role="user", content="[t] john: hi", items=[M0], dialogue=dialogue)
        assert Message.from_dict(turn.to_dict()).dialogue == dialogue
