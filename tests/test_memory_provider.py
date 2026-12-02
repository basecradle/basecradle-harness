"""The pluggable memory seam: the `MemoryProvider` interface, the default, and the hooks.

Two layers are pinned here:

1. **Unit** — the default `SqliteMemoryProvider` implements tools + store and leaves
   `observe`/`context` as no-ops (the behavior-preserving default), and
   `memory_provider_from_env` selects sqlite by default, a custom class by dotted path,
   and errors clearly on a bad value.
2. **Integration** — a stub provider proves the wake fires `observe` after *each*
   exchange and injects `context` into the persistent Turn-0 brief, against a respx-mocked
   platform. The cast is the fixed fiction: Nova Digital (`nova`, AI) is the agent; John
   Doe (`john`).
"""

import hmac
from hashlib import sha256
from importlib import metadata

import httpx
import pytest
import respx
from basecradle import BaseCradle

from basecradle_harness import (
    Harness,
    MemoryExchange,
    MemoryProvider,
    MemoryScope,
    MemoryTool,
    SqliteMemoryProvider,
    SqliteMemoryStore,
    WakeAgent,
    _memory_provider,
    memory_provider_from_env,
)
from basecradle_harness._context import Compactor, ContextBudget
from basecradle_harness._memory_provider import (
    PALACE_PATH_VARS,
    _palace_path,
    configured_mempalace_name,
    describe_memory_provider,
    memory_provider_named,
)
from basecradle_harness._mempalace import MemPalaceMemoryProvider
from basecradle_harness._messages import Message
from tests.conftest import MEMPALACE_SELECTORS

# --- the default SQLite provider: tools + store, no-op hooks ------------------


def test_sqlite_provider_supplies_the_memory_tool_over_its_store(tmp_path):
    provider = SqliteMemoryProvider(tmp_path / "memory.db")
    tools = provider.tools()

    assert [type(t) for t in tools] == [MemoryTool]
    assert isinstance(provider.store, SqliteMemoryStore)
    # The tool dispatches onto the provider's one store — a write through the tool is
    # readable straight off the store, so the model's ops and any hook share state.
    tools[0].run(action="write", key="city", value="Dallas")
    assert provider.store.read("city") == "Dallas"
    provider.close()


def test_sqlite_provider_hooks_are_no_ops(tmp_path):
    """The default provider keeps explicit-memory behavior: observe/context do nothing."""
    provider = SqliteMemoryProvider(tmp_path / "memory.db")
    scope = MemoryScope(agent="agent-uuid", timeline="tl-uuid", query="anything")

    assert provider.context(scope) is None
    # observe is a no-op that must not raise and must not write anything.
    provider.observe(MemoryExchange(user="hi", assistant="hello", scope=scope))
    assert provider.store.list() == "No memories stored yet."
    provider.close()


def test_sqlite_provider_close_closes_the_shared_store(tmp_path):
    provider = SqliteMemoryProvider(tmp_path / "memory.db")
    provider.store.write("k", "v")  # opens the connection
    assert provider.store._conn is not None
    provider.close()
    assert provider.store._conn is None


def test_tool_given_a_shared_store_does_not_close_it(tmp_path):
    """A tool sharing a provider's store leaves closing to the provider that owns it."""
    store = SqliteMemoryStore(tmp_path / "memory.db")
    tool = MemoryTool(store=store)
    tool.run(action="write", key="k", value="v")  # opens the connection

    tool.close()  # the tool does not own the store
    assert store._conn is not None  # still open — the provider closes it
    store.close()


# --- provider selection from the environment ---------------------------------


def test_from_env_defaults_to_sqlite(monkeypatch):
    monkeypatch.delenv("HARNESS_MEMORY_PROVIDER", raising=False)
    assert isinstance(memory_provider_from_env(), SqliteMemoryProvider)


def test_from_env_sqlite_explicit_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", "SQLite")
    assert isinstance(memory_provider_from_env(), SqliteMemoryProvider)


def test_from_env_home_points_the_store_at_the_agent_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", "sqlite")
    provider = memory_provider_from_env(home=tmp_path)
    assert provider.store.path == tmp_path / "memory.db"


def test_from_env_home_points_the_palace_at_the_agent_home(
    monkeypatch, tmp_path, mempalace_selector
):
    """The MemPalace palace is per-agent, beside the SQLite default — the isolation that keeps two
    agents on one box from sharing a mind."""
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", mempalace_selector)
    monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)

    assert memory_provider_from_env(home=tmp_path).palace_path == tmp_path / "mempalace"


# MemPalace's own palace-path vars, read in upstream's order (issue #409). The adapter honors them
# because the `mempalace` CLI does: the harness publishes its binding into `~/.mempalace/config.json`,
# which sits *below* these vars in upstream's precedence — so an adapter that ignored them would let
# any exported var split the two halves again, silently, with the publication unable to say so.


def test_palace_path_prefers_mempalaces_own_env_var(monkeypatch, tmp_path, mempalace_selector):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", mempalace_selector)
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "elsewhere"))

    assert memory_provider_from_env(home=tmp_path).palace_path == tmp_path / "elsewhere"


def test_the_palace_path_vars_are_upstreams_three_in_upstreams_order():
    """The documented name, the 3.11 short alias (MemPalace#2366), the legacy spelling (#1026)."""
    assert PALACE_PATH_VARS == ("MEMPALACE_PALACE_PATH", "MEMPALACE_PALACE", "MEMPAL_PALACE_PATH")


@pytest.mark.parametrize("rank", range(len(PALACE_PATH_VARS)))
def test_each_palace_path_var_wins_over_those_after_it_and_an_empty_one_falls_through(
    monkeypatch, tmp_path, mempalace_selector, rank
):
    """Every var before ``rank`` is set but **empty**, so it falls through rather than winning as
    "set"; the one at ``rank`` names a palace; every one after it names another, and loses."""
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", mempalace_selector)
    for index, var in enumerate(PALACE_PATH_VARS):
        monkeypatch.setenv(var, "" if index < rank else str(tmp_path / var))

    winner = tmp_path / PALACE_PATH_VARS[rank]
    assert memory_provider_from_env(home=tmp_path).palace_path == winner


def test_every_palace_path_var_empty_falls_back_to_the_agent_home(
    monkeypatch, tmp_path, mempalace_selector
):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", mempalace_selector)
    for var in PALACE_PATH_VARS:
        monkeypatch.setenv(var, "")

    assert memory_provider_from_env(home=tmp_path).palace_path == tmp_path / "mempalace"


@pytest.mark.mempalace
def test_the_palace_path_vars_are_the_ones_upstream_reads_and_resolve_as_upstream_does(
    monkeypatch, tmp_path
):
    """The mirror held to its source (issue #1026): it fell behind once, when 3.11 added an alias.

    The names are read off the property upstream resolves the palace with, so a variable upstream
    adds, drops or reorders fails here on the next lock bump rather than splitting the agent's
    palace from the CLI's. Then each one, alone and set over the ones after it, resolves to the
    same palace on both sides, a ``~`` included.
    """
    import inspect
    import re

    config = pytest.importorskip("mempalace.config")
    source = inspect.getsource(config.MempalaceConfig.palace_path.fget)

    assert tuple(re.findall(r'os\.environ\.get\("([A-Z_]+)"\)', source)) == PALACE_PATH_VARS

    for rank in range(len(PALACE_PATH_VARS)):
        for index, var in enumerate(PALACE_PATH_VARS):
            monkeypatch.setenv(var, "" if index < rank else f"~/palaces/{var}")
        upstream = config.MempalaceConfig(config_dir=str(tmp_path / "config")).palace_path

        assert str(_palace_path(tmp_path / "home")) == upstream


def test_each_mempalace_name_binds_its_own_adapter_over_the_one_palace(
    monkeypatch, tmp_path, mempalace_selector, mempalace_not_installed
):
    """`mempalace` binds the adapter issue #1011 built; `mempalace-previous` the one before it.

    Issue #1010 gave the previous adapter its second name so that this issue could give
    `mempalace` to the new one with no agent's behaviour changing: every agent names
    `mempalace-previous` before it rolls. Both bind the one palace and contribute the same tools, and
    each reports the name it was selected by, in its lowercase spelling, so an agent's cutover and
    its rollback are visible to the NOC. Case-insensitive like every built-in.
    """
    from basecradle_harness._mempalace_provider import MemPalaceProvider

    monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)
    monkeypatch.delenv("MEMPAL_PALACE_PATH", raising=False)
    expected = MemPalaceProvider if mempalace_selector == "mempalace" else MemPalaceMemoryProvider

    for spelling in (mempalace_selector, mempalace_selector.upper()):
        monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", spelling)
        provider = memory_provider_from_env(home=tmp_path)

        assert type(provider) is expected
        assert provider.palace_path == tmp_path / "mempalace"
        assert [tool.name for tool in provider.tools()] == ["memory_search"]
        assert provider.name == mempalace_selector
        assert describe_memory_provider(provider) == (mempalace_selector, None)
        named = memory_provider_named(spelling, tmp_path)
        assert type(named) is expected
        assert named.name == mempalace_selector


def test_the_mempalace_extras_version_is_reported_under_either_name(
    tmp_path, monkeypatch, mempalace_selector
):
    """The version is the `mempalace` distribution's under both names (issue #1010)."""
    monkeypatch.setattr(metadata, "version", lambda dist: {"mempalace": "3.5.0"}[dist])
    provider = memory_provider_named(mempalace_selector, tmp_path)

    assert describe_memory_provider(provider) == (mempalace_selector, "3.5.0")


def test_the_adapter_built_directly_keeps_its_name_and_refuses_another(tmp_path):
    """Built directly with no name, the adapter is `mempalace`, what it always reported. A name that is not one of its own is refused, so no
    report or line can carry a provider value the selection does not know."""
    assert describe_memory_provider(MemPalaceMemoryProvider(tmp_path / "palace"))[0] == "mempalace"
    with pytest.raises(ValueError, match="not a name of the MemPalace adapter"):
        MemPalaceMemoryProvider(tmp_path / "palace", name="sqlite")


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("mempalace", "mempalace"),
        ("mempalace-previous", "mempalace-previous"),
        (" MemPalace-Previous ", "mempalace-previous"),
        ("sqlite", "mempalace"),
        ("", "mempalace"),
        (None, "mempalace"),
    ],
)
def test_a_palace_command_names_the_adapter_as_the_agents_setting_does(
    monkeypatch, setting, expected
):
    """`basecradle-harness-palace-check` opens a palace by path, so it takes its `provider=` from
    the agent's setting when that names the adapter, and is `mempalace` otherwise."""
    if setting is None:
        monkeypatch.delenv("HARNESS_MEMORY_PROVIDER", raising=False)
    else:
        monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", setting)

    assert configured_mempalace_name() == expected


def test_the_paired_selector_list_is_the_modules_own():
    """Every name the module accepts for MemPalace runs the paired tests (`conftest`)."""
    assert set(MEMPALACE_SELECTORS) == _memory_provider._MEMPALACE_SELECTORS


def test_an_unknown_value_is_told_every_built_in_name(monkeypatch):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", "nodots")
    with pytest.raises(ValueError, match="'mempalace', 'mempalace-previous'"):
        memory_provider_from_env()


def test_from_env_loads_a_custom_provider_by_dotted_path(monkeypatch):
    """A 'module:Class' value imports any MemoryProvider subclass — the custom-provider seam."""
    monkeypatch.setenv(
        "HARNESS_MEMORY_PROVIDER", "basecradle_harness._memory_provider:SqliteMemoryProvider"
    )
    assert isinstance(memory_provider_from_env(), SqliteMemoryProvider)


def test_from_env_rejects_a_meaningless_value(monkeypatch):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", "nodots")
    with pytest.raises(ValueError, match="not a known provider"):
        memory_provider_from_env()


def test_from_env_rejects_a_non_provider_target(monkeypatch):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", "json:dumps")
    with pytest.raises(TypeError, match="not a MemoryProvider"):
        memory_provider_from_env()


def test_from_env_reports_an_unimportable_path(monkeypatch):
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", "no_such_module:Thing")
    with pytest.raises(ValueError, match="Could not import"):
        memory_provider_from_env()


# --- the bound provider's manifest identity (issue #269) ----------------------
#
# `--resolved-config` reports the memory axis off these, so what they pin is that the answer
# comes from the provider **object that was bound**, never from a re-read of the env var — the
# whole point being that a dropped `HARNESS_MEMORY_PROVIDER` must be *visible* as a silent
# fallback to SQLite, not reported as whatever the introspecting shell happened to be told.


class _CustomProvider(MemoryProvider):
    """A custom provider: not a built-in, so it names itself by import path."""


class _TunedSqliteProvider(SqliteMemoryProvider):
    """A *subclass* of a built-in — a custom provider, and reported as one."""


def test_describe_names_the_default_sqlite_provider_with_no_backing_package(tmp_path):
    """`sqlite` ships inside the harness (stdlib sqlite3), so it has no separately-pinned
    package: the version is `None`, not a second copy of `harness_version`."""
    assert describe_memory_provider(SqliteMemoryProvider(tmp_path / "memory.db")) == (
        "sqlite",
        None,
    )


def test_describe_names_a_bound_mempalace_provider_whose_extra_is_missing(
    tmp_path, mempalace_not_installed
):
    """Bound to MemPalace with the extra *not installed* → `("mempalace", None)`.

    A real, reachable state: binding is lazy (the adapter imports MemPalace only on the first
    `observe`/`context`), so an agent selects the provider fine and then loses its memory at the
    first wake. `None` on the version of a *named* backing package is the defect signal that
    catches it off-box. The extra's absence is faked, so the case holds in a venv that has it.
    """
    assert describe_memory_provider(MemPalaceMemoryProvider(tmp_path / "palace")) == (
        "mempalace",
        None,
    )


def test_describe_reports_the_mempalace_extras_installed_version(tmp_path, monkeypatch):
    """With the extra installed, the version is ground truth read off its distribution — the
    field basecradle-noc#195's `pinned_extra_versions` drift axis compares against the pin.
    The distribution metadata is faked, so the version is the test's whatever is installed."""
    monkeypatch.setattr(metadata, "version", lambda dist: {"mempalace": "3.5.0"}[dist])

    assert describe_memory_provider(MemPalaceMemoryProvider(tmp_path / "palace")) == (
        "mempalace",
        "3.5.0",
    )


def test_describe_reads_the_bound_class_not_the_env_var(monkeypatch):
    """A dotted path naming a *built-in* class reports the built-in's alias: the bound object is
    the truth, so the two spellings of one provider can never report as two different ones."""
    monkeypatch.setenv(
        "HARNESS_MEMORY_PROVIDER", "basecradle_harness._memory_provider:SqliteMemoryProvider"
    )
    assert describe_memory_provider(memory_provider_from_env())[0] == "sqlite"


def test_describe_names_a_custom_provider_by_its_import_path():
    """A custom provider reports the `module:Class` actually bound — including a subclass of a
    built-in, which *is* a custom provider and must not hide behind the built-in's alias.

    Its version is `None`: the harness pins no package for someone else's class, and a module's
    name is not its distribution's — so there is nothing here it can honestly report.
    """
    assert describe_memory_provider(_CustomProvider()) == (
        "tests.test_memory_provider:_CustomProvider",
        None,
    )
    assert describe_memory_provider(_TunedSqliteProvider())[0] == (
        "tests.test_memory_provider:_TunedSqliteProvider"
    )


# --- a stub provider, wired through a real wake -------------------------------

BC_URL = "https://basecradle.com"
FAKE_TOKEN = "bc_uat_KqI8zFxkQ0OZ8vYwT7mWcVtR3nSdLpEa"
NOVA_UUID = "019e7750-66ee-79c8-ad8a-bbb6ea7c2bcc"  # the agent (me)
JOHN_UUID = "019e7750-66ee-7e50-9e54-3bf8c3d6a8f1"  # the human
TIMELINE_UUID = "019e7750-66ee-7f53-829f-13a8a710b6da"
OTHER_TIMELINE = "019e7740-1d2e-7a3b-8c4d-5e6f7a8b9c0d"  # another of the agent's timelines
MSELF = "019e7750-9a9a-7b7b-8c8c-0a0b0c0d0e0f"  # the agent's own prior post (oldest)
M0 = "019e7751-4a1b-7c2d-8e3f-1a2b3c4d5e6f"
M1 = "019e7752-5b2c-7d3e-9f40-2b3c4d5e6f70"
REPLY = "019e7755-8e5f-7f70-9283-5e6f70819203"


def _message(*, uuid, body, mine=False):
    actor = (
        {"uuid": NOVA_UUID, "handle": "nova", "name": "Nova Digital", "kind": "ai"}
        if mine
        else {"uuid": JOHN_UUID, "handle": "john", "name": "John Doe", "kind": "human"}
    )
    return {
        "type": "message",
        "created_at": "2026-06-04T00:00:00.000Z",
        "updated_at": "2026-06-04T00:00:00.000Z",
        "user": actor,
        "timeline": {"uuid": TIMELINE_UUID},
        "content": {"uuid": uuid, "body": body},
    }


def _dashboard():
    return {"identity": {"uuid": NOVA_UUID, "handle": "nova", "name": "Nova Digital", "kind": "ai"}}


def _timeline():
    return {
        "timeline": {
            "uuid": TIMELINE_UUID,
            "name": "Test",
            "locked": False,
            "created_at": "2026-06-01T00:00:00.000Z",
            "updated_at": "2026-06-02T00:00:00.000Z",
            "owner": {"uuid": JOHN_UUID, "handle": "john", "name": "John Doe", "kind": "human"},
            "participants": [
                {"uuid": NOVA_UUID, "handle": "nova", "name": "Nova Digital", "kind": "ai"}
            ],
        },
        "items": [],
    }


class RecordingProvider(MemoryProvider):
    """A stub provider that records every observed exchange and injects a fixed context."""

    INJECTED = "Recalled: John lives in Dallas."

    def __init__(self):
        self.observed: list[MemoryExchange] = []
        self.context_scopes: list[MemoryScope] = []

    def observe(self, exchange):
        self.observed.append(exchange)

    def context(self, scope):
        self.context_scopes.append(scope)
        return self.INJECTED


class _CannedModel:
    def __init__(self, text="Hello, John."):
        self.text = text
        #: The turns the model was shown on its last call — the only place the ephemeral
        #: per-wake brief is observable, since it is never written to the transcript (#275).
        self.shown: list[Message] = []

    def chat(self, messages, tools=None):
        self.shown = list(messages)
        return Message.assistant(content=self.text)


@pytest.fixture
def platform():
    with respx.mock(base_url=BC_URL, assert_all_called=False) as router:
        router.get("/users/dashboard").mock(return_value=httpx.Response(200, json=_dashboard()))
        router.get("/users/dashboard.md").mock(
            return_value=httpx.Response(200, text="# Dashboard\n\nWelcome.\n")
        )
        router.get(f"/timelines/{TIMELINE_UUID}").mock(
            return_value=httpx.Response(200, json=_timeline())
        )
        router.post(f"/timelines/{TIMELINE_UUID}/messages").mock(
            return_value=httpx.Response(
                201, json={"message": _message(uuid=REPLY, body="reply", mine=True)}
            )
        )
        router.get("/assets").mock(
            return_value=httpx.Response(200, json={"assets": [], "next_cursor": None})
        )
        router.get("/webhook_events").mock(
            return_value=httpx.Response(200, json={"webhook_events": [], "next_cursor": None})
        )
        router.get("/tasks").mock(
            return_value=httpx.Response(200, json={"tasks": [], "next_cursor": None})
        )
        yield router


def _serve_messages(platform, *pages):
    """Serve the newest-first message list; the LAST page repeats for every read.

    A #226 message wake reads the list several times per turn (initial gather + Loop-1 settle +
    Loop-2 staleness re-checks), so the given pages are served once in order and the last one
    repeats — a re-read after the mark advanced yields nothing newer.
    """
    queue = [httpx.Response(200, json=p) for p in pages]

    def _serve(request):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    platform.get("/messages").mock(side_effect=_serve)


def _wake(home, memory_provider):
    client = BaseCradle(token=FAKE_TOKEN)
    harness = Harness(_CannedModel(), home=home)
    return WakeAgent(
        harness,
        timeline=TIMELINE_UUID,
        client=client,
        onboard=True,
        memory_provider=memory_provider,
    )


def test_observe_fires_once_for_a_batched_exchange(platform, tmp_path):
    """Two unseen peer messages → ONE batched exchange → the provider observes it once (#226).

    A prior self-post is the oldest message, so the first-wake split replies to *everything*
    after it (both peer messages). Under the #226 many-to-one batch reply that is a single
    exchange — both incoming messages seeded as one turn, one reply — so `observe` fires once,
    with both messages in `user` and the single reply in `assistant`.
    """
    _serve_messages(
        platform,
        {
            "messages": [
                _message(uuid=M1, body="Second?"),
                _message(uuid=M0, body="First?"),
                _message(uuid=MSELF, body="earlier", mine=True),
            ],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    agent.wake()

    assert len(provider.observed) == 1  # one exchange for the whole batch
    (exchange,) = provider.observed
    assert "First?" in exchange.user and "Second?" in exchange.user  # both, oldest-first
    assert exchange.assistant == "Hello, John."  # the single batched reply
    # Scope is the agent identity, with the timeline as metadata (cross-timeline memory).
    assert exchange.scope.agent == NOVA_UUID
    assert exchange.scope.timeline == TIMELINE_UUID


def test_context_is_injected_into_the_turn0_brief(platform, tmp_path):
    """Recalled memory reaches the *model* inside the per-wake brief — and, like the rest of
    the brief, is never written to the transcript (issue #275): it is a fresh retrieval each
    wake, so a persisted copy would be a stale answer to an old question, re-billed forever."""
    _serve_messages(
        platform, {"messages": [_message(uuid=M0, body="Where do I live?")], "next_cursor": None}
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    agent.wake()

    model = agent.harness.provider
    shown = [m for m in model.shown if RecordingProvider.INJECTED in (m.content or "")]
    assert shown, "the provider's context() output should ride the brief the model was shown"
    history = agent.harness.session(agent.source).history
    assert not [m for m in history if RecordingProvider.INJECTED in (m.content or "")]
    # The hook was scoped to the agent and handed the incoming turn as the retrieval query.
    assert provider.context_scopes[0].agent == NOVA_UUID
    assert provider.context_scopes[0].query == "[2026-06-04T00:00:00.000Z] john: Where do I live?"


def test_a_self_skip_does_not_observe(platform, tmp_path):
    """The agent's own post is skipped — no exchange, so observe never fires for it."""
    _serve_messages(
        platform,
        {"messages": [_message(uuid=M0, body="my own post", mine=True)], "next_cursor": None},
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    agent.wake()

    assert provider.observed == []


def test_memory_observes_a_silent_turn(platform, tmp_path):
    """A peer states a fact, the agent stays silent — and memory keeps it anyway (issue #293).

    **The founder's acceptance test for the Unspoken Channel**, and the reason `_observe` is now
    unconditional. Under silence-default the agent posts nothing on most turns; the old guard
    (`if reply.strip()` — observe only when a reply posted) would therefore have made memory *stop
    seeing* the very messages the agent chose not to answer. That inverts what memory is for: "my
    birthday is Feb. 16, 1977" is worth remembering precisely when nobody needed to reply to it.

    So the trigger and the (unspoken) narration are handed to the provider on every **engaged**
    turn, spoken or not — which is what makes the fact recallable from another timeline later.
    """
    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M0, body="My birthday is Feb. 16, 1977.")],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    client = BaseCradle(token=FAKE_TOKEN)
    # A model that says nothing to the timeline (no tools, so nothing *can* be posted) and ends its
    # turn with a plain thought — the shape of an ordinary silent turn.
    harness = Harness(_CannedModel(text="Noted — no reply needed."), home=tmp_path)
    agent = WakeAgent(
        harness, timeline=TIMELINE_UUID, client=client, onboard=True, memory_provider=provider
    )

    posted = agent.wake()

    assert posted == []  # silence: nothing reached the timeline
    assert len(provider.observed) == 1  # but the exchange was still observed
    exchange = provider.observed[0]
    assert "My birthday is Feb. 16, 1977." in exchange.user
    assert exchange.assistant == "Noted — no reply needed."  # the narration, not a posted reply


BRIEF = (
    "019e7750-7a1b-7c2d-8e3f-4a5b6c7d8e9f"  # a peer's fact, posted before the agent's first wake
)
PROBE_MSG = "019e7750-8b2c-7d3e-9f40-5b6c7d8e9fa0"
FACT = "John here.\n\nTwo facts for later:\n1. Your codename is AMBER-FOX-17.\n2. Lyra."
POINTER = "The two questions are in the message above."
PROBE_SECRET = "noc-probe-secret-for-tests"


def _probe(nonce="n0nce"):
    """A valid `BCNOC1` under PROBE_SECRET: ordinary content to the harness since issue #955."""
    payload = f"BCNOC1 {nonce}".encode()
    return f"BCNOC1 {nonce} {hmac.new(PROBE_SECRET.encode(), payload, sha256).hexdigest()}"


def test_a_first_wake_observes_the_backlog_it_seeded_as_context(platform, tmp_path):
    """A fact stated *above* the message that woke the agent is remembered, not only read.

    **The live miss on `@fred`** (issue #733): a peer stated two facts, then posted a pointer to
    them. A first wake replies to the newest message and seeds the older backlog into the
    transcript as context, so the model read the facts and acknowledged them — and only the
    pointer was mined. In the next timeline the palace held the pointer and the agent's paraphrase,
    never the peer's own words.

    So the seeded peer message is observed too, **as its own user-only exchange** in the shape it
    would have had arriving on its own, and the turn's exchange is unchanged: the pointer and the
    reply that answered it.
    """
    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M1, body=POINTER), _message(uuid=BRIEF, body=FACT)],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    agent.wake()

    seeded, turn = provider.observed  # the backlog first: it is observed before the turn
    assert POINTER in turn.user and FACT not in turn.user
    assert turn.assistant == "Hello, John."
    assert seeded.user == f"[2026-06-04T00:00:00.000Z] john: {FACT}"  # the live dialogue shape
    assert seeded.assistant == ""
    assert seeded.scope.agent == NOVA_UUID and seeded.scope.timeline == TIMELINE_UUID
    # Each says which it is, so a provider can keep the seed out of this wake's recall (#746).
    assert (seeded.seeded, turn.seeded) == (True, False)


def test_the_seeded_backlog_keeps_out_what_the_live_path_never_mines(platform, tmp_path):
    """The agent's own posts are seeded as context and still never mined; a `BCNOC1` is mined.

    The self-filter drops an own post before any turn on the live path, so seeding one as context
    must not become a back door into the palace. A `BCNOC1` is ordinary content (issue #955): the
    live path mines it, so the seed does too.
    """
    _serve_messages(
        platform,
        {
            "messages": [
                _message(uuid=M1, body=POINTER),
                _message(uuid=MSELF, body="my own earlier post", mine=True),
                _message(uuid=PROBE_MSG, body=_probe()),
                _message(uuid=BRIEF, body=FACT),
            ],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    client = BaseCradle(token=FAKE_TOKEN)
    agent = WakeAgent(
        Harness(_CannedModel(), home=tmp_path),
        timeline=TIMELINE_UUID,
        client=client,
        onboard=True,
        memory_provider=provider,
        probe_secret=PROBE_SECRET,
    )

    agent.wake()

    mined = [exchange.user for exchange in provider.observed]
    assert any(FACT in user for user in mined)
    assert any(_probe() in user for user in mined)
    assert not any("my own earlier post" in user for user in mined)
    assert len(mined) == 3  # the turn's exchange, and the two peer messages seeded above it


def test_the_seeded_backlog_is_in_memory_before_the_model_is_called(platform, tmp_path):
    """A wake killed in the model call has already left the backlog in memory.

    `Session.send` persists the seeded history before the model runs, and a later bootstrap never
    seeds a transcript that already holds a conversation, so a backlog observed only after the turn
    would be lost for good by any wake that died inside it — a signal skips a ``finally``. The model
    here records what memory held at the moment it was called, and then fails.
    """
    provider = RecordingProvider()

    class _DyingModel:
        held: list[str] = []

        def chat(self, messages, tools=None):
            _DyingModel.held = [exchange.user for exchange in provider.observed]
            raise RuntimeError("killed in the model call")

    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M1, body=POINTER), _message(uuid=BRIEF, body=FACT)],
            "next_cursor": None,
        },
    )
    agent = WakeAgent(
        Harness(_DyingModel(), home=tmp_path),
        timeline=TIMELINE_UUID,
        client=BaseCradle(token=FAKE_TOKEN),
        onboard=True,
        memory_provider=provider,
    )

    with pytest.raises(RuntimeError, match="killed in the model call"):
        agent.wake()

    assert _DyingModel.held == [f"[2026-06-04T00:00:00.000Z] john: {FACT}"]


def test_a_seeded_message_with_no_body_is_observed_and_never_breaks_the_wake(platform, tmp_path):
    """The SDK hands a JSON ``null`` body through as ``None``; the marker check must not raise on it,
    because it now runs before the turn, where a raise would cost the peer their reply."""
    empty = _message(uuid=BRIEF, body=None)
    _serve_messages(
        platform, {"messages": [_message(uuid=M1, body=POINTER), empty], "next_cursor": None}
    )
    provider = RecordingProvider()
    agent = WakeAgent(
        Harness(_CannedModel(), home=tmp_path),
        timeline=TIMELINE_UUID,
        client=BaseCradle(token=FAKE_TOKEN),
        onboard=True,
        memory_provider=provider,
        probe_secret=PROBE_SECRET,
    )

    agent.wake()

    assert POINTER in provider.observed[-1].user  # the turn ran and was observed


def test_at_most_the_newest_default_window_of_a_seeded_backlog_is_observed(platform, tmp_path):
    """``HARNESS_CONTEXT_MESSAGES=all`` seeds a whole timeline, and each observe is a mining pass of
    its own, so what is observed is bounded: the newest `DEFAULT_CONTEXT_MESSAGES`, oldest first."""
    from basecradle_harness._basecradle import DEFAULT_CONTEXT_MESSAGES

    older = [
        _message(uuid=f"019e7750-{i:04x}-7000-8000-{i:012x}", body=f"backlog message {i}")
        for i in range(DEFAULT_CONTEXT_MESSAGES + 10)
    ]
    _serve_messages(
        platform,
        {"messages": [_message(uuid=M1, body=POINTER), *reversed(older)], "next_cursor": None},
    )
    provider = RecordingProvider()
    agent = WakeAgent(
        Harness(_CannedModel(), home=tmp_path),
        timeline=TIMELINE_UUID,
        client=BaseCradle(token=FAKE_TOKEN),
        onboard=True,
        memory_provider=provider,
        context_messages=None,
    )

    agent.wake()

    seeded = [exchange.user.rsplit(" ", 1)[-1] for exchange in provider.observed[:-1]]
    assert seeded == [str(i) for i in range(10, DEFAULT_CONTEXT_MESSAGES + 10)]


def test_a_transcript_that_already_holds_the_conversation_seeds_and_observes_nothing(
    platform, tmp_path
):
    """No re-seed, no re-mine: a mark lost under a kept transcript observes only its own turn."""
    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M1, body=POINTER), _message(uuid=BRIEF, body=FACT)],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)
    agent.harness.session(agent.source).history.append(Message.user(content="an earlier turn"))

    agent.wake()

    assert [FACT in exchange.user for exchange in provider.observed] == [False]


STAMP = "[2026-06-04T00:00:00.000Z]"


def test_a_first_wake_recalls_against_the_question_above_the_pointer(platform, tmp_path):
    """The recall query carries the seeded backlog, not only the pointer that woke the agent.

    **The second half of the live miss on `@fred`** (issue #744): a peer posted two questions, then
    "the two questions are in the message above". A first wake answers the newest message, and the
    recall query was that message alone, so the palace was searched for a pointer's words. With an
    identical candidate pool the reranker kept the fact drawers in one wake and dropped them in the
    next, and the agent declined. The question is the backlog the model is handed to read, so it
    joins the query, after the batch.
    """
    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M1, body=POINTER), _message(uuid=BRIEF, body=FACT)],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    agent.wake()

    (scope,) = provider.context_scopes
    assert scope.query == f"{STAMP} john: {POINTER}\n{STAMP} john: {FACT}"


def test_the_recall_query_is_the_whole_batch_not_its_newest_message(platform, tmp_path):
    """Every message the turn answers is searched for, the newest first.

    `MemoryScope.query`'s contract is the incoming turn's text, and a batched turn is every unseen
    message (#226). Searching with ``batch[-1]`` alone meant the earlier messages of a burst were
    never searched for at all (issue #744). The newest leads because the embedding reads the start
    of the query, and the newest is the one the reply answers.
    """
    _serve_messages(
        platform,
        {
            "messages": [
                _message(uuid=M1, body="And what was my codename?"),
                _message(uuid=M0, body="Where do I live?"),
            ],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    agent.wake(trigger=M0)  # reply to M0 and everything newer: one batch of two, nothing seeded

    (scope,) = provider.context_scopes
    assert scope.query == f"{STAMP} john: And what was my codename?\n{STAMP} john: Where do I live?"


def test_the_seeded_part_of_the_query_is_newest_first_and_capped(platform, tmp_path):
    """``HARNESS_CONTEXT_MESSAGES=all`` can seed a whole timeline; the query carries a bounded part.

    The message nearest the reply comes first, so it is the one the cut never reaches, and
    nothing past `RECALL_CONTEXT_CAP` characters of backlog reaches the search (issue #744).
    """
    from basecradle_harness._wake import RECALL_CONTEXT_CAP

    older = [
        _message(uuid=f"019e7750-{i:04x}-7000-8000-{i:012x}", body=f"backlog message {i} " * 20)
        for i in range(200)
    ]
    _serve_messages(
        platform,
        {"messages": [_message(uuid=M1, body=POINTER), *reversed(older)], "next_cursor": None},
    )
    provider = RecordingProvider()
    agent = WakeAgent(
        Harness(_CannedModel(), home=tmp_path),
        timeline=TIMELINE_UUID,
        client=BaseCradle(token=FAKE_TOKEN),
        onboard=True,
        memory_provider=provider,
        context_messages=None,
    )

    agent.wake()

    (scope,) = provider.context_scopes
    batch, seeded = scope.query.split("\n", 1)
    assert batch == f"{STAMP} john: {POINTER}"
    assert seeded.startswith(f"{STAMP} john: backlog message 199 ")
    assert len(seeded) <= RECALL_CONTEXT_CAP
    assert "backlog message 190 " not in seeded


def test_a_burst_keeps_its_newest_message_whole_and_first_and_caps_the_rest(platform, tmp_path):
    """However much arrived unseen, the query is the newest message plus a bounded remainder.

    The newest message, whole, is exactly the query 0.161.4 sent, so nothing a wake searched for
    before is lost; the earlier messages of a long burst share `RECALL_CONTEXT_CAP` with the
    backlog, so neither the embedding's window nor the reranker's prompt grows with the burst.
    """
    from basecradle_harness._wake import RECALL_CONTEXT_CAP

    newest = "What did I tell you about the deploy? " * 40  # longer than the cap, never cut
    burst = [
        _message(uuid=f"019e7750-{i:04x}-7000-8000-{i:012x}", body=f"burst message {i} " * 20)
        for i in range(30)
    ]
    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M1, body=newest), *reversed(burst)],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    agent.wake(trigger=burst[0]["content"]["uuid"])  # reply to the whole burst: nothing seeded

    (scope,) = provider.context_scopes
    head = f"{STAMP} john: {newest}"
    assert scope.query.startswith(head + "\n" + f"{STAMP} john: burst message 29 ")
    assert len(scope.query) <= len(head) + 1 + RECALL_CONTEXT_CAP
    assert "burst message 0 " not in scope.query


def test_the_recall_query_keeps_out_own_posts(platform, tmp_path):
    """The query ranks against the seeded messages memory keeps, and no others (`_seeded_peers`).

    A `BCNOC1` is a peer's ordinary message (issue #955), so it is in the query like any other.
    """
    _serve_messages(
        platform,
        {
            "messages": [
                _message(uuid=M1, body=POINTER),
                _message(uuid=MSELF, body="my own earlier post", mine=True),
                _message(uuid=PROBE_MSG, body=_probe()),
                _message(uuid=BRIEF, body=FACT),
            ],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()
    agent = WakeAgent(
        Harness(_CannedModel(), home=tmp_path),
        timeline=TIMELINE_UUID,
        client=BaseCradle(token=FAKE_TOKEN),
        onboard=True,
        memory_provider=provider,
        probe_secret=PROBE_SECRET,
    )

    agent.wake()

    (scope,) = provider.context_scopes
    probe = _probe()
    assert scope.query == f"{STAMP} john: {POINTER}\n{STAMP} john: {probe}\n{STAMP} john: {FACT}"


def test_turn0_recall_skips_what_this_wake_filed_from_its_seed_and_the_tool_does_not(
    platform, tmp_path, fake_mempalace, monkeypatch
):
    """This wake's seeded backlog never spends a Turn-0 slot; a deliberate search still finds it.

    **The measured cost on `@fred`** (issue #746): a first wake files its seeded backlog before the
    turn (#733), and the recall query carries that backlog (#744), so the drawers just filed were
    the closest matches by construction — 4 of 10 injected slots went to the question the model was
    reading in its transcript. Here the searcher ranks every drawer it holds, this wake's first, as
    the real palace did, and one slot is all there is: the old memory must win it.
    """
    monkeypatch.delenv("HARNESS_MEMPALACE_RERANK_MODEL", raising=False)
    _, searcher = fake_mempalace
    palace = tmp_path / "palace"
    old = {
        "text": "> [2026-06-01T00:00:00.000Z] john: I live in Dallas.",
        "source_file": f"/elsewhere/conversations/{OTHER_TIMELINE}.{'a' * 32}.md",
        "room": "technical",
    }

    def search_memories(query, palace_path, **kwargs):
        # Everything mined so far, this wake's files first: the shape that cost Fred his slots.
        filed = [
            {"text": path.read_text(), "source_file": str(path), "room": "technical"}
            for path in sorted((palace / "conversations").glob("*.md"))
        ]
        return {"results": (filed + [old])[: kwargs["n_results"]]}

    searcher.search_memories = search_memories
    provider = MemPalaceMemoryProvider(palace, n_results=1, reranker=None)
    recalled: list[str | None] = []
    context = provider.context

    def spy(scope):
        recalled.append(context(scope))
        return recalled[-1]

    provider.context = spy
    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M1, body=POINTER), _message(uuid=BRIEF, body=FACT)],
            "next_cursor": None,
        },
    )

    _wake(tmp_path / "home", provider).wake()

    (block,) = recalled
    assert "I live in Dallas." in block
    assert "AMBER-FOX-17" not in block
    # The deliberate surface sees everything, this wake's seed included. (By now the turn's own
    # exchange is filed too, so it asks for room for all three.)
    (tool,) = provider.tools()
    assert "AMBER-FOX-17" in tool.run("codename", n_results=3)


def test_every_wake_begins_on_the_memory_provider_and_a_raising_hook_costs_nothing(
    platform, tmp_path
):
    """`wake()` may run twice in one process, so per-wake provider state is reset per wake.

    MemPalace keeps the files a wake filed from its seeded backlog out of *that* wake's recall
    (issue #746); a second wake inheriting the record would never recall them. The hook is guarded
    like every memory hook: one that raises is logged and the wake goes on.
    """
    _serve_messages(platform, {"messages": [], "next_cursor": None})

    class Counting(RecordingProvider):
        begun = 0

        def begin_wake(self):
            Counting.begun += 1
            raise RuntimeError("a provider bug")

    agent = _wake(tmp_path, Counting())

    agent.wake()
    agent.wake()

    assert Counting.begun == 2


def test_a_raising_hook_never_breaks_the_wake(platform, tmp_path):
    """observe/context that raise degrade gracefully — the wake still completes."""

    class BrokenProvider(MemoryProvider):
        def observe(self, exchange):
            raise RuntimeError("observe boom")

        def context(self, scope):
            raise RuntimeError("context boom")

    _serve_messages(platform, {"messages": [_message(uuid=M0, body="hi")], "next_cursor": None})
    agent = _wake(tmp_path, BrokenProvider())

    posted = agent.wake()  # must not raise

    assert posted == []  # the model called no tools, so it said nothing — and that is fine
    # The wake ran to completion despite both hooks raising: the message is marked seen, so it is
    # never re-read. (A memory backend hiccup must cost the memory, never the turn.)
    assert agent.marks.get(TIMELINE_UUID) == M0


# === Compaction never touches memory (issue #561) ===
#
# The transcript is outside the agent — the harness owns it, compacts it, and deletes it with its
# timeline, summary included. Memory is inside the agent. The two are never connected: the summary
# is a transcript concern, and nothing about compacting one may reach a memory provider by any route
# (a write to its store, a mined exchange, even a read of an attribute).


class _SummarizingModel:
    """A model that answers every call with a summary and reports a call big enough to compact."""

    last_tokens_in = 100_000  # over half of the 128 K floor

    def chat(self, messages, tools=None):
        return Message.assistant(content="WORK DONE: I posted the weekly report, asset 0198…")


def test_a_compaction_touches_no_memory_surface(platform, tmp_path):
    touched: list[str] = []

    class Untouchable(MemoryProvider):
        """Every surface raises, and every attempt is recorded — a guard cannot swallow the proof."""

        def __getattribute__(self, name):
            if name.startswith("__"):
                return object.__getattribute__(self, name)
            touched.append(name)
            raise AssertionError(f"compaction reached the memory provider: .{name}")

    model = _SummarizingModel()
    harness = Harness(model, home=tmp_path, compactor=Compactor(model, ContextBudget(model)))
    # A real wake agent, bound to the provider exactly as the entry point binds it — so a route
    # from the compactor to memory wired at construction is inside what this proves.
    WakeAgent(
        harness,
        timeline=TIMELINE_UUID,
        client=BaseCradle(token=FAKE_TOKEN),
        onboard=True,
        memory_provider=Untouchable(),
    )
    history = [
        m
        for i in range(20)
        for m in (Message.user(f"[{i}] hi " + "x" * 400), Message.assistant(content="y" * 400))
    ]

    assert harness.compactor.maybe_compact(history) is True

    assert "WORK DONE" in history[0].content  # the summary landed in the transcript…
    assert touched == []  # …and nowhere else


# --- an exchange is filed with its secrets blanked (issue #999) ------------------------------------

#: A fabricated secret of no listed shape, configured for the agent: only the value half catches it.
_CONFIGURED_SECRET = "Pz4Wq8Lm2Xv7Tn9Rb5Kc3Hd6Jf1Gs0Ya"
#: A fabricated GitHub token: the shape half catches it.
_SHAPED_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def test_an_exchange_is_filed_with_its_secrets_blanked_and_the_rest_kept(
    platform, tmp_path, monkeypatch, caplog
):
    """`@briggs`'s rule: blank the value, leave the definition's own marker, file the rest — before
    any provider sees the exchange, so before it is split into drawers or written as a file."""
    monkeypatch.setenv("FAL_KEY", _CONFIGURED_SECRET)
    body = f"Use {_CONFIGURED_SECRET} for fal and {_SHAPED_SECRET} for GitHub, then report back."
    _serve_messages(platform, {"messages": [_message(uuid=M0, body=body)], "next_cursor": None})
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    with caplog.at_level("INFO", logger="basecradle_harness"):
        agent.wake()

    (exchange,) = provider.observed
    assert _CONFIGURED_SECRET not in exchange.user and _SHAPED_SECRET not in exchange.user
    assert "Use [redacted] for fal and [redacted] for GitHub, then report back." in exchange.user
    assert exchange.assistant == "Hello, John."  # the rest of the exchange is filed as it was
    assert f"secrets redacted kind=exchange count=2 timeline={TIMELINE_UUID}" in caplog.text
    assert _CONFIGURED_SECRET not in caplog.text  # the count never carries the text


@pytest.mark.parametrize("gap", ["", " ", "\t", "\xa0", "\x1b", "\x00", "\n", "\r\n"], ids=repr)
def test_an_exchange_is_filed_without_a_value_a_gap_stands_before(
    platform, tmp_path, monkeypatch, gap
):
    """Issue #1035: a gap between a credential's name and its value never keeps the value, in the
    exchange memory is handed as on every other path."""
    secret = "secretsecret12345"
    body = f"Deploy with A_TOKEN={gap}{secret} and tell me when it is done."
    _serve_messages(platform, {"messages": [_message(uuid=M0, body=body)], "next_cursor": None})
    provider = RecordingProvider()
    _wake(tmp_path, provider).wake()

    (exchange,) = provider.observed
    assert secret not in exchange.user
    assert "A_TOKEN='<a redacted value>' and tell me when it is done." in exchange.user


@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
def test_an_exchange_is_filed_without_a_private_key_that_spans_lines(platform, tmp_path, named):
    """Issue #1039: a private key pasted over many lines, whoever named it, is filed without one
    line of its body, and the words after it are filed as they were."""
    body_lines = [
        ("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCFabricatedMemoryKey" + str(n) * 13)[:64] for n in range(3)
    ]
    key = "\n".join(["-----BEGIN PRIVATE KEY-----", *body_lines, "-----END PRIVATE KEY-----"])
    pasted = f'PRIVATE_KEY="{key}"' if named else key
    body = f"Here is the deploy key:\n{pasted}\nPlease install it."
    _serve_messages(platform, {"messages": [_message(uuid=M0, body=body)], "next_cursor": None})
    provider = RecordingProvider()
    _wake(tmp_path, provider).wake()

    (exchange,) = provider.observed
    assert not any(line in exchange.user for line in body_lines)
    assert "BEGIN PRIVATE KEY" not in exchange.user
    marker = "PRIVATE_KEY='<a redacted value>'" if named else "[redacted]"
    assert f"Here is the deploy key:\n{marker}\nPlease install it." in exchange.user


def test_an_exchange_the_redaction_cannot_run_on_is_never_filed(
    platform, tmp_path, monkeypatch, caplog
):
    """If the scrub cannot run, nothing is written: the raw exchange is never filed instead."""
    _serve_messages(
        platform, {"messages": [_message(uuid=M0, body="Remember this.")], "next_cursor": None}
    )

    def broken(text):
        raise RuntimeError("the redaction failed")

    monkeypatch.setattr("basecradle_harness._wake.scrub_counted", broken)
    provider = RecordingProvider()
    agent = _wake(tmp_path, provider)

    with caplog.at_level("INFO", logger="basecradle_harness"):
        agent.wake()

    assert provider.observed == []
    assert "memory op=observe result=skipped reason=redaction_failed" in caplog.text


# --- every exchange names the item it answered (issue #1011) ---------------------------------------

T0 = "019e7770-5555-7eee-8fff-506172839405"


def _task(*, uuid, instructions):
    return {
        "type": "task",
        "created_at": "2026-06-10T00:00:00.000Z",
        "updated_at": "2026-06-10T00:00:00.000Z",
        "user": {"uuid": JOHN_UUID, "handle": "john", "name": "John Doe", "kind": "human"},
        "timeline": {"uuid": TIMELINE_UUID},
        "content": {
            "uuid": uuid,
            "instructions": instructions,
            "activate_at": "2026-06-11T06:00:00+00:00",
            "status": "activated",
        },
    }


def test_a_batch_is_named_by_its_newest_message(platform, tmp_path):
    _serve_messages(
        platform,
        {
            "messages": [
                _message(uuid=M1, body="Second?"),
                _message(uuid=M0, body="First?"),
                _message(uuid=MSELF, body="earlier", mine=True),
            ],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()

    _wake(tmp_path, provider).wake()

    ((exchange),) = provider.observed
    assert exchange.item == M1  # newest, never the oldest that owns the anchor
    assert exchange.task_instructions is None


def test_a_seeded_message_is_named_by_its_own_uuid(platform, tmp_path):
    _serve_messages(
        platform,
        {
            "messages": [_message(uuid=M1, body=POINTER), _message(uuid=BRIEF, body=FACT)],
            "next_cursor": None,
        },
    )
    provider = RecordingProvider()

    _wake(tmp_path, provider).wake()

    seeded, turn = provider.observed
    assert (seeded.item, turn.item) == (BRIEF, M1)


def test_a_task_activation_is_named_by_the_task_and_carries_its_instructions(platform, tmp_path):
    _serve_messages(platform, {"messages": [], "next_cursor": None})
    platform.get("/tasks").mock(
        return_value=httpx.Response(
            200,
            json={
                "tasks": [_task(uuid=T0, instructions="Report the build status.")],
                "next_cursor": None,
            },
        )
    )
    provider = RecordingProvider()

    _wake(tmp_path, provider).wake()

    ((exchange),) = provider.observed
    assert exchange.item == T0
    assert exchange.task_instructions == "Report the build status."
    assert "Report the build status." in exchange.user


def test_a_task_activations_instructions_are_redacted_with_the_exchange(
    platform, tmp_path, monkeypatch
):
    monkeypatch.setenv("FAL_KEY", _CONFIGURED_SECRET)
    _serve_messages(platform, {"messages": [], "next_cursor": None})
    platform.get("/tasks").mock(
        return_value=httpx.Response(
            200,
            json={
                "tasks": [_task(uuid=T0, instructions=f"Rotate {_CONFIGURED_SECRET} weekly.")],
                "next_cursor": None,
            },
        )
    )
    provider = RecordingProvider()

    _wake(tmp_path, provider).wake()

    ((exchange),) = provider.observed
    assert exchange.task_instructions == "Rotate [redacted] weekly."


def test_under_the_new_adapter_a_redaction_failure_writes_neither_record_nor_drawer(
    platform, tmp_path, monkeypatch, fake_mempalace
):
    """`Redact before the record is written. If the scrub cannot run, write neither.`"""
    from basecradle_harness._mempalace_provider import MemPalaceProvider

    _serve_messages(
        platform, {"messages": [_message(uuid=M0, body="Remember this.")], "next_cursor": None}
    )

    def broken(text):
        raise RuntimeError("the redaction failed")

    monkeypatch.setattr("basecradle_harness._wake.scrub_counted", broken)
    convo_miner, _ = fake_mempalace
    provider = MemPalaceProvider(tmp_path / "palace", sleep=lambda seconds: None)

    _wake(tmp_path, provider).wake()

    assert convo_miner.filed == []
    assert not provider.records.root.exists()
