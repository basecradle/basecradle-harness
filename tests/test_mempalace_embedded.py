"""The harness opens a palace only when ChromaDB is embedded (issue #1068).

MemPalace opens its palace with ChromaDB's ``PersistentClient`` and leaves one setting alone,
``chroma_api_impl``, which ChromaDB reads from ``CHROMA_API_IMPL`` or a ``.env`` in the working
directory. Set to ChromaDB's HTTP client, the same call talks to a server: every exchange filed is
sent to it, and its answers are parsed by ``orjson``, which `osv-scanner.toml` dismisses three
advisories for on the strength of this refusal. These tests hold the refusal at every door, with
both libraries faked; ``test_mempalace_embedded_real.py`` holds it on the real ones.
"""

import ast
import logging
import traceback
from pathlib import Path

import pytest

from basecradle_harness import _mempalace, _palace_check, _prune, _scrub
from basecradle_harness._memory_provider import MemoryExchange, MemoryScope
from basecradle_harness._mempalace import MemPalaceMemoryProvider, PalaceRefused, cli_config_dir
from basecradle_harness._mempalace_provider import MemPalaceProvider
from tests.conftest import run_through_engine

HTTP = "chromadb.api.fastapi.FastAPI"
AGENT = "019a3b2c-4d5e-7f60-8a1b-000000000001"
TIMELINE = "019a3b2c-4d5e-7f60-8a1b-2c3d4e5f6a7b"
ITEM = "019e7800-0000-7000-8000-000000000001"

ADAPTERS = {
    "mempalace": MemPalaceProvider,
    "mempalace-previous": MemPalaceMemoryProvider,
}


@pytest.fixture
def palace(tmp_path):
    """A palace directory that exists, so nothing short-circuits before MemPalace is asked."""
    found = tmp_path / "harness" / "mempalace"
    found.mkdir(parents=True)
    return found


@pytest.fixture(params=ADAPTERS)
def provider(request, palace, fake_mempalace):
    return ADAPTERS[request.param](palace, agent="nova")


def _exchange():
    return MemoryExchange(
        user="[2026-12-12T10:00:00Z] john: Where is the key?",
        assistant="Under the flowerpot.",
        scope=MemoryScope(agent=AGENT, timeline=TIMELINE),
        item=ITEM,
    )


def _errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


def test_an_embedded_chromadb_is_not_refused(provider, fake_mempalace, caplog):
    convo_miner, _ = fake_mempalace

    provider.observe(_exchange())
    provider.search("the key")

    assert len(convo_miner.filed) == 1
    assert _errors(caplog) == []


@pytest.mark.parametrize(
    "impl",
    [
        HTTP,
        "chromadb.api.async_fastapi.AsyncFastAPI",
        # Not a spelling this harness knows to be embedded, so not one it opens.
        "chromadb.api.something_new.Api",
        "",
    ],
)
def test_any_other_implementation_files_nothing_and_searches_nothing(
    provider, fake_mempalace, fake_chromadb, impl
):
    convo_miner, searcher = fake_mempalace
    fake_chromadb.impl = impl

    with pytest.raises(PalaceRefused, match="chroma_api_impl"):
        provider.observe(_exchange())
    with pytest.raises(PalaceRefused, match="chroma_api_impl"):
        provider.search("the key")

    assert convo_miner.filed == []
    assert searcher.opened == 0


def test_settings_that_cannot_be_read_are_refused(provider, fake_chromadb):
    """One bad ChromaDB setting makes them all unreadable; what they would open is unknown."""

    class ValidationError(ValueError):
        """Pydantic's shape: the setting's name in ``errors()``, its value quoted in the text."""

        def errors(self):
            return [{"loc": ("chroma_server_headers",), "input": "Bearer fake-header-value"}]

    fake_chromadb.impl = ValidationError("input_value='Bearer fake-header-value'")

    with pytest.raises(PalaceRefused) as refusal:
        provider.search("the key")

    assert "could not be read (ValidationError: chroma_server_headers)" in str(refusal.value)
    assert "correct chroma_server_headers there" in str(refusal.value)
    # A wake logs the whole chain, so the value must be nowhere in it, not only out of the message.
    assert "fake-header-value" not in "".join(traceback.format_exception(refusal.value))


def test_settings_unreadable_for_a_reason_with_no_name_still_say_so(provider, fake_chromadb):
    """A ``.env`` that is not UTF-8, for one."""
    fake_chromadb.impl = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    with pytest.raises(PalaceRefused, match=r"could not be read \(UnicodeDecodeError\).*\.env"):
        provider.search("the key")


def test_a_chromadb_that_cannot_run_here_is_relayed_and_blames_no_setting(provider, fake_chromadb):
    fake_chromadb.impl = RuntimeError("Chroma requires sqlite3 >= 3.35.0.")

    with pytest.raises(PalaceRefused, match=r"sqlite3 >= 3\.35\.0") as refusal:
        provider.search("the key")

    assert ".env" not in str(refusal.value)


def test_a_second_refusal_after_the_setting_was_fixed_is_logged_again(
    provider, fake_chromadb, caplog
):
    for impl in (HTTP, _mempalace._EMBEDDED_CHROMA, HTTP):
        fake_chromadb.impl = impl
        try:
            provider.search("the key")
        except PalaceRefused:
            pass

    assert len(_errors(caplog)) == 2


def test_the_error_names_the_setting_and_is_logged_once_a_process(provider, fake_chromadb, caplog):
    fake_chromadb.impl = HTTP

    for _ in range(3):
        with pytest.raises(PalaceRefused):
            provider.search("the key")

    (line,) = _errors(caplog)
    assert "chroma_api_impl" in line
    assert "CHROMA_API_IMPL" in line
    assert ".env" in line
    assert HTTP in line


def test_the_search_tool_tells_the_model_what_is_wrong(provider, fake_chromadb):
    """A refusal costs the call, not the wake, as any tool failure does."""
    fake_chromadb.impl = HTTP

    result = run_through_engine(provider.tools()[0], query="the key")

    assert "MemPalace memory is refused" in result
    assert "CHROMA_API_IMPL" in result


def test_a_refused_exchange_is_filed_by_the_next_wake_that_is_not_refused(
    palace, fake_mempalace, fake_chromadb
):
    """`mempalace` records before it files, so undoing the setting loses nothing said meanwhile."""
    convo_miner, _ = fake_mempalace
    fake_chromadb.impl = HTTP
    with pytest.raises(PalaceRefused):
        MemPalaceProvider(palace, agent="nova").observe(_exchange())
    assert convo_miner.filed == []

    fake_chromadb.impl = _mempalace._EMBEDDED_CHROMA
    MemPalaceProvider(palace, agent="nova").begin_wake()

    (drawer,) = convo_miner.filed
    assert "flowerpot" in drawer["text"]


@pytest.mark.parametrize("name", ADAPTERS)
@pytest.mark.parametrize(
    "command",
    [
        (_scrub.main, ["--palace", "{palace}"]),
        (_scrub.main, ["--palace", "{palace}", "--apply"]),
        (_prune.main, ["--palace", "{palace}"]),
        (_prune.main, ["--palace", "{palace}", "--restore", "any"]),
        (_palace_check.main, ["{home}"]),
        (_palace_check.main, ["{home}", "--practice-observe"]),
        (_palace_check.main, ["{home}", "--register-off-wing"]),
        (_palace_check.main, ["{home}", "--stamp-chunker-version"]),
        (_palace_check.main, ["{home}", "--relocate-source-file", "--previous-home", "/gone"]),
        (_palace_check.main, ["{home}", "--sample", "3", "--pool-diagnosis"]),
    ],
    ids=lambda command: " ".join([command[0].__module__.rpartition("._")[2], *command[1][1:]]),
)
def test_every_palace_command_refuses_and_opens_nothing(
    command, name, palace, fake_mempalace, fake_chromadb, monkeypatch, capsys
):
    convo_miner, searcher = fake_mempalace
    monkeypatch.setenv("HARNESS_MEMORY_PROVIDER", name)
    fake_chromadb.impl = HTTP
    main, arguments = command

    code = main([a.format(palace=palace, home=palace.parent) for a in arguments])

    assert code == 1
    assert "MemPalace memory is refused" in capsys.readouterr().err
    assert (convo_miner.filed, convo_miner.calls, searcher.opened) == ([], [], 0)


def test_asking_where_mempalace_keeps_its_config_opens_no_palace_and_is_not_refused(
    mempalace_config, fake_chromadb, tmp_path
):
    """The orphan sweep and the CLI binding ask only that, and a refusal would fail them for nothing."""
    fake_chromadb.impl = HTTP
    mempalace_config.config_dir = tmp_path / "config"

    assert cli_config_dir() == tmp_path / "config"


def test_nothing_else_in_the_package_imports_mempalace_or_chromadb():
    """The one door is the only door, whatever module a later change opens a palace from."""
    package = Path(_mempalace.__file__).parent
    found = []
    for path in sorted(package.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Call):  # __import__("…"), import_module("…"), f-strings too
                called = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if called not in ("__import__", "import_module"):
                    continue
                given = [*node.args, *(keyword.value for keyword in node.keywords)]
                names = [c.value for a in given for c in ast.walk(a) if _is_text(c)]
            else:
                continue
            found += [
                (path.name, name)
                for name in names
                if name.partition(".")[0] in ("mempalace", "chromadb", "orjson")
            ]

    assert sorted(found) == [
        ("_mempalace.py", "chromadb.config"),  # `_require_embedded_chroma`, reading the setting
        ("_mempalace.py", "mempalace"),  # `_import`, the package
        ("_mempalace.py", "mempalace."),  # `_import`, the submodule
    ]


def _is_text(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def test_a_missing_chromadb_is_still_the_missing_extra(provider, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "chromadb", None)
    monkeypatch.setitem(sys.modules, "chromadb.config", None)

    with pytest.raises(ImportError, match=r"basecradle-harness\[mempalace\]"):
        provider.search("the key")
