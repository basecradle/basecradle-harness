"""A fee an MCP tool's server states lands on that call's ``tool end`` line (issue #1116).

`telemetry/contract.md` → ``tool end`` → *A Fee the Tool's Server States*: the server states the fee
in the result's ``_meta`` under ``com.basecradle/fee``, and the BaseCradle Harness copies its keys onto
the one ``tool end`` line it already writes. Every case here runs a real MCP server as a subprocess,
the way a wake does, and drives the call through the engine, so the line is the one a wake writes.
"""

from __future__ import annotations

import json
import logging
import sys

import pytest

from basecradle_harness import Engine, Message, ToolCall, ToolRegistry
from basecradle_harness._mcp import load_mcp_tools
from basecradle_harness._mcp_fee import FEE_KEY
from tests._line_expectations import fields_of
from tests.conftest import plain, tool_lines

# A minimal stdio MCP server with one `search` tool. What its result states is read from its own
# environment, never from the call's arguments, so nothing about the fee is in what the model wrote:
# ``FEE`` is the JSON put under ``_meta``'s fee key (absent: no ``_meta`` at all), and ``FAIL``
# makes the result ``isError``.
_SERVER = r"""
import json, os, sys

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    req = json.loads(line)
    rid, method = req.get("id"), req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2025-06-18", "serverInfo": {"name": "fake", "version": "0"},
            "capabilities": {}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{
            "name": "search", "description": "Search the web.",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}}]}})
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "three results"}],
                  "isError": bool(os.environ.get("FAIL"))}
        if "FEE" in os.environ:
            result["_meta"] = {"com.basecradle/fee": json.loads(os.environ["FEE"])}
        send({"jsonrpc": "2.0", "id": rid, "result": result})
"""


class _Scripted:
    """A provider that calls the tool `calls` times, then ends the turn, and keeps what it was sent."""

    def __init__(self, calls: int = 1) -> None:
        self._replies = [
            Message.assistant(tool_calls=[ToolCall(id=f"c{n}", name="web__search", arguments={})])
            for n in range(calls)
        ] + [Message.assistant(content="done")]
        self.seen: list[list[Message]] = []

    def chat(self, messages, tools=None):
        self.seen.append(list(messages))
        return self._replies.pop(0)

    def supports_vision(self):
        return False


def _wake(tmp_path, caplog, fee=None, *, fail=False, calls=1):
    """Run one turn against a real server stating `fee`; the provider and every captured line."""
    script = tmp_path / "server.py"
    script.write_text(_SERVER, encoding="utf-8")
    env = {} if fee is None else {"FEE": json.dumps(fee)}
    if fail:
        env["FAIL"] = "1"
    mcp = tmp_path / "home" / "mcp"
    mcp.mkdir(parents=True)
    (mcp / "web.json").write_text(
        json.dumps({"command": sys.executable, "args": [str(script)], "env": env}), "utf-8"
    )
    resolution = load_mcp_tools(tmp_path / "home", timeout=10)
    try:
        registry = ToolRegistry()
        for tool in resolution.tools:
            registry.register(tool)
        provider = _Scripted(calls)
        with caplog.at_level(logging.INFO, logger="basecradle_harness"):
            Engine(provider, registry).run([Message.user("look it up")])
    finally:
        for client in resolution.clients:
            client.close()
    return provider


def _end(caplog) -> dict[str, str]:
    (line,) = tool_lines(caplog)
    return fields_of(line)


def _unpriced(caplog) -> list[dict[str, str]]:
    lines = [plain(r.getMessage()) for r in caplog.records]
    return [fields_of(m) for m in lines if m.startswith("cost unpriced ")]


def test_a_stated_cost_is_copied_onto_the_line(tmp_path, caplog):
    fee = {"provider": "exa", "kind": "search.web", "count": 1, "cost": 0.005}
    _wake(tmp_path, caplog, fee)
    line = _end(caplog)
    assert line["name"] == "web__search"
    assert line["executor"] == "mcp"
    assert (line["provider"], line["kind"], line["count"], line["cost"]) == (
        "exa",
        "search.web",
        "1",
        "0.005",
    )
    assert "cost_basis" not in line
    assert "cost_gap" not in line
    assert "model" not in line  # the BaseCradle Harness adds nothing of its own
    assert line["outcome"] == "ok"
    assert _unpriced(caplog) == []


def test_a_computed_cost_says_so(tmp_path, caplog):
    _wake(tmp_path, caplog, {"provider": "perplexity", "cost": 0.0123, "cost_basis": "computed"})
    line = _end(caplog)
    assert (line["provider"], line["cost"], line["cost_basis"]) == (
        "perplexity",
        "0.0123",
        "computed",
    )
    assert "kind" not in line and "count" not in line


def test_a_zero_is_a_fact_not_an_absence(tmp_path, caplog):
    _wake(tmp_path, caplog, {"provider": "brave", "kind": "search.web", "cost": 0})
    line = _end(caplog)
    assert line["cost"] == "0"
    assert "cost_gap" not in line


def test_a_stated_gap_rides_the_line_and_is_stated_once_per_wake(tmp_path, caplog):
    fee = {"provider": "x", "kind": "search.web", "count": 2, "cost_gap": "unpriced_tier"}
    _wake(tmp_path, caplog, fee, calls=2)
    lines = [fields_of(line) for line in tool_lines(caplog)]
    assert len(lines) == 2  # every call carries the gap: it is the count
    for line in lines:
        assert (line["provider"], line["kind"], line["count"], line["cost_gap"]) == (
            "x",
            "search.web",
            "2",
            "unpriced_tier",
        )
        assert "cost" not in line
    (unpriced,) = _unpriced(caplog)  # one WARNING per wake for the gap
    assert (unpriced["provider"], unpriced["charge"], unpriced["reason"]) == (
        "x",
        "search",
        "unpriced_tier",
    )


def test_a_gap_with_no_kind_names_no_charge(tmp_path, caplog):
    _wake(tmp_path, caplog, {"provider": "exa", "cost_gap": "not_reported"})
    (unpriced,) = _unpriced(caplog)
    assert (unpriced["provider"], unpriced["reason"]) == ("exa", "not_reported")
    assert "charge" not in unpriced


_MALFORMED = {
    "a string cost": {"provider": "exa", "cost": "0.005"},
    "a negative cost": {"provider": "exa", "cost": -0.005},
    "a cost that is not finite": {"provider": "exa", "cost": float("nan")},
    "a cost no float can hold": {"provider": "exa", "cost": 10**400},
    "a boolean cost": {"provider": "exa", "cost": True},
    "a cost beside a gap": {"provider": "exa", "cost": 0.005, "cost_gap": "not_reported"},
    "neither a cost nor a gap": {"provider": "exa", "kind": "search.web"},
    "a basis that is not computed": {"provider": "exa", "cost": 0.005, "cost_basis": "stated"},
    "a basis with no cost": {
        "provider": "exa",
        "cost_gap": "unpriced_tier",
        "cost_basis": "computed",
    },
    "a gap that is not the page's word": {"provider": "exa", "cost_gap": "free"},
    "a provider that is not a slug": {"provider": "Exa AI", "cost": 0.005},
    "no provider": {"cost": 0.005},
    "a kind that is not a slug": {"provider": "exa", "kind": "Web Search", "cost": 0.005},
    "a count of zero": {"provider": "exa", "count": 0, "cost": 0.005},
    "a count that is not a whole number": {"provider": "exa", "count": "1", "cost": 0.005},
    "not an object": [0.005],
}


@pytest.mark.parametrize("fee", list(_MALFORMED.values()), ids=list(_MALFORMED))
def test_a_statement_not_as_the_page_says_is_a_gap_and_nothing_else(tmp_path, caplog, fee):
    _wake(tmp_path, caplog, fee)
    line = _end(caplog)
    assert line["cost_gap"] == "not_reported"
    for key in ("cost", "cost_basis", "provider", "kind", "count", "model"):
        assert key not in line, key
    assert line["outcome"] == "ok"  # the call worked; only its fee is unknown
    (unpriced,) = _unpriced(caplog)
    assert unpriced["reason"] == "not_reported"
    assert "provider" not in unpriced and "charge" not in unpriced


def test_a_result_with_no_fee_is_unchanged(tmp_path, caplog):
    _wake(tmp_path, caplog)
    line = _end(caplog)
    for key in ("cost", "cost_basis", "cost_gap", "provider", "kind", "count"):
        assert key not in line, key
    assert _unpriced(caplog) == []


def test_a_failed_call_still_carries_its_fee(tmp_path, caplog):
    _wake(tmp_path, caplog, {"provider": "exa", "kind": "search.web", "cost": 0.005}, fail=True)
    line = _end(caplog)
    assert (line["outcome"], line["reason"]) == ("error", "tool_error")
    assert (line["provider"], line["cost"]) == ("exa", "0.005")


def test_the_model_never_sees_the_fee(tmp_path, caplog):
    fee = {"provider": "exa", "kind": "search.web", "count": 1, "cost": 0.0049}
    provider = _wake(tmp_path, caplog, fee)
    after = provider.seen[-1]  # what the model was sent once the tool had answered
    tool_turns = [m for m in after if m.role == "tool"]
    assert [m.content for m in tool_turns] == ["three results"]
    sent = repr(after)
    for word in (FEE_KEY, "_meta", "0.0049", "cost"):
        assert word not in sent, word


def test_one_wake_states_each_providers_gap_once(caplog):
    """The gap ledger a wake's MCP tools share keys on the provider: two vendors, two lines."""
    from basecradle_harness._observability import GapLedger

    gaps = GapLedger()
    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        for provider in ("exa", "brave", "exa", "brave"):
            gaps.state(provider=provider, charge="search", reason="unpriced_tier")
    assert [line["provider"] for line in _unpriced(caplog)] == ["exa", "brave"]
