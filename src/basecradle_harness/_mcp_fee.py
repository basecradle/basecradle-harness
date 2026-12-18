"""A fee an MCP tool's server states, read off the call's result for its ``tool end`` line (issue #1116).

A tool that runs in an MCP server can cost money the BaseCradle Harness cannot see: the server calls
a vendor (a search, a fetch) and bills its own account. The fleet's rule is the telemetry contract's
(`telemetry/contract.md` → ``tool end`` → *A Fee the Tool's Server States*): the server, or a program
in front of it, states the fee in the result's ``_meta`` under ``com.basecradle/fee``, and the caller
copies each key onto the ``tool end`` line it already writes for that call. Nothing is added of the
BaseCradle Harness's own, and no second line is written.

**A statement is read, never repaired.** Every key is checked against what the page says it is, and
a statement that fails any check is not trusted in part: the line carries ``cost_gap=not_reported``
and nothing else from it, because a figure the BaseCradle Harness half-believes is a figure nobody
can stand behind, and dropping it in silence would make a billed call look free. What fails:

- not an object, or an object stating neither ``cost`` nor ``cost_gap``, or both;
- a ``cost`` that is not a finite number at or above zero (a bool is not a number here);
- a ``cost_basis`` other than ``computed``, or one with no ``cost`` beside it;
- a ``cost_gap`` that is not one of the words of ``cost unpriced``;
- a ``provider`` that is absent or not a slug (``[a-z0-9._-]+``): a dollar nobody billed is not one
  the fleet can attribute;
- a ``kind`` that is not a slug (``[a-z0-9_.:-]+``), or a ``count`` that is not a whole number of
  uses, one or more.

A key the page does not name is ignored, never copied: the caller adds nothing of its own, and it
copies nothing the page does not define.

**The model never sees it.** ``_meta`` is not content, and `_mcp._render_tool_result` reads only the
result's ``content``, so a fee is never shown to the model, where it would be spend on every later
turn of the conversation.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from basecradle_harness._observability import (
    AUDIO_CHARGE,
    IMAGE_CHARGE,
    NOT_REPORTED,
    RATES_UNAVAILABLE,
    SEARCH_CHARGE,
    UNKNOWN_MODEL,
    UNPRICED_HOST,
    UNPRICED_TIER,
    ComputedCost,
)

#: Where the statement sits in a ``tools/call`` result's ``_meta`` (`telemetry/contract.md`).
FEE_KEY = "com.basecradle/fee"

#: The words a ``cost_gap`` may be: ``cost unpriced``'s reasons (`telemetry/contract.md`).
GAP_WORDS = frozenset(
    {UNKNOWN_MODEL, UNPRICED_TIER, UNPRICED_HOST, RATES_UNAVAILABLE, NOT_REPORTED}
)

#: `telemetry/contract.md` → Provider Names: a provider is ``[a-z0-9._-]+``.
_PROVIDER = re.compile(r"[a-z0-9._-]+")
#: `telemetry/contract.md` → Values: ``kind`` is a slug, ``[a-z0-9_.:-]``.
_KIND = re.compile(r"[a-z0-9_.:-]+")

#: The ``charge`` a gap's ``cost unpriced`` line names, from the family of the fee's ``kind``
#: (``search.web`` → ``search``), as every other tool fee's gap is named. A kind of another family,
#: or none, has no word in ``charge``'s vocabulary, so the line leaves ``charge`` out.
_CHARGES = {"search": SEARCH_CHARGE, "image": IMAGE_CHARGE, "audio": AUDIO_CHARGE}


@dataclass(frozen=True)
class StatedFee:
    """What a server stated, as the ``tool end`` line will carry it.

    ``cost`` is a `ComputedCost` when the server said ``cost_basis=computed``, so the line's own
    formatter writes ``cost_basis`` beside it; ``cost_gap`` stands in its place when there is none.
    """

    provider: str | None = None
    kind: str | None = None
    count: int | None = None
    cost: float | None = None
    cost_gap: str | None = None

    @property
    def charge(self) -> str | None:
        """The ``charge`` of this fee's ``cost unpriced`` line, or ``None`` for no word to name it."""
        if self.kind is None:
            return None
        return _CHARGES.get(self.kind.split(".", 1)[0])


#: A statement that is not what the page says: the gap, and nothing else from it.
UNTRUSTED = StatedFee(cost_gap=NOT_REPORTED)


def stated_fee(result: Mapping[str, Any]) -> StatedFee | None:
    """The fee a ``tools/call`` result states, or ``None`` when it states none (a tool with no fee)."""
    meta = result.get("_meta")
    if not isinstance(meta, Mapping) or FEE_KEY not in meta:
        return None
    return _read(meta[FEE_KEY])


def _read(statement: Any) -> StatedFee:
    if not isinstance(statement, Mapping):
        return UNTRUSTED
    provider = statement.get("provider")
    if not isinstance(provider, str) or not _PROVIDER.fullmatch(provider):
        return UNTRUSTED
    kind = statement.get("kind")
    if kind is not None and (not isinstance(kind, str) or not _KIND.fullmatch(kind)):
        return UNTRUSTED
    count = statement.get("count")
    if count is not None and (not isinstance(count, int) or isinstance(count, bool) or count < 1):
        return UNTRUSTED
    has_cost, has_gap = "cost" in statement, "cost_gap" in statement
    if has_cost == has_gap:
        return UNTRUSTED
    basis = statement.get("cost_basis")
    if "cost_basis" in statement and (basis != "computed" or not has_cost):
        return UNTRUSTED
    if has_gap:
        gap = statement["cost_gap"]
        if not isinstance(gap, str) or gap not in GAP_WORDS:
            return UNTRUSTED
        return StatedFee(provider=provider, kind=kind, count=count, cost_gap=gap)
    cost = statement["cost"]
    if not _is_number(cost) or cost < 0:
        return UNTRUSTED
    figure = ComputedCost(cost) if basis == "computed" else float(cost)
    return StatedFee(provider=provider, kind=kind, count=count, cost=figure)


def _is_number(value: Any) -> bool:
    """A real, finite number a dollar can be: never a bool, a string, ``nan`` or an infinity.

    JSON decodes a long run of digits to a Python ``int`` of any size, which no float can hold:
    ``math.isfinite`` raises on it, and so would every formatter downstream, so it is refused here
    rather than let it fail a call that worked.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
