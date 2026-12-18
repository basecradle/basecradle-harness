"""Stopping one refused tool call that a model repeats in a row (issue #1038).

The step cap bounds a turn's total work; nothing bounded **the same refused call, repeated**. On
2026-11-28 an agent's model called ``tasks`` with ``action=create`` and no ``instructions`` 43 times in
one turn, was refused 43 times with the same words, and burned the turn to its cap (``steps=48/48``)
on a context of more than 300,000 tokens, leaving its real job undone. Feeding a failure back is how a
model recovers (`Engine._run_tool`), but a model stuck in that shape cannot hear the error, so
handing it the same error again does nothing.

So the engine keeps one `Repeats` per turn, and a call is refused without running once **the same
call** has been refused **the same way** `LIMIT` times in a row:

- **The same call** is the same tool with the same arguments, compared by a digest of their
  canonical JSON (key order does not matter, nothing else is forgiven).
- **The same way** is the same ``reason`` and the same result text, the words the model was handed.
  A failure whose text varies (a vendor error carrying a request id) never forms a streak, and that
  is deliberate: the guard is about a call that will not come out differently, which is what
  identical words for identical arguments say.
- **A refusal**, never a fault at the far end that the shared retry policy calls transient
  (`_retry.RETRYABLE_REASONS`: a rate limit, a vendor's 5xx, a dropped or timed-out transport, a
  mangled body). Those can clear with no other call in between, so they never start or extend a
  streak; nor does a call whose arguments cannot be digested at all (`_call`).
- **In a row** is the turn's dispatch order: any other call, run or refused, ends the streak, and so
  does the same call succeeding. A call that differs from the streak's is always run, so a model
  that corrects itself is never stopped, and a call another call may have changed the answer to is
  never judged by what it got before. The cost of that strictness is stated rather than hidden: a
  model alternating a broken call with a working one is not caught here, and the step cap still
  bounds it.

**A nudge, not a bound — stated so nobody reads more into it.** A refused repeat still costs the
step it was made in, and the model is still called on the whole context at the next step; what
changes is what it is told. Ending the turn early would be the harness forcing the model's inaction,
which it never does (`_unspoken`), so a model that keeps repeating the call after the notice is
still bounded by the step cap alone, as before. The notice is the one lever left: different words,
naming the loop, where the same error had stopped being heard.

Counted per turn (one `Engine.run`), because the turn is the unit the step cap bounds and the
incident was a turn burning to that cap; a new turn arrives with new input, and is judged fresh.
The recovery's re-issue (`Engine.run_tool`) never reads or writes a streak: it repairs a dead
wake's transcript, it is not a turn. A refused repeat writes the ordinary ``tool end`` line with
``reason=repeated_refusal`` (`telemetry/contract.md` → `tool end`), one per call refused, so the fleet
counts both that the guard fired and how long a model kept at it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from basecradle_harness._retry import RETRYABLE_REASONS

#: How many identical refusals in a row a call gets before the next identical one is not run.
#: Three: one refusal is the model learning the tool's rule, a second is a careless retry, and a
#: third with byte-identical arguments and an identical answer is the loop. Small on purpose: the
#: sooner the model reads words that name the loop, the more of its step budget is left when it does.
LIMIT = 3

#: The ``reason=`` slug of the `tool end` line for a call refused here (`telemetry/contract.md` → `tool end`).
REASON = "repeated_refusal"


class Repeats:
    """One turn's streak of identical refusals: the last refused call, and how many times in a row.

    Not thread-safe, and need not be: the engine dispatches a turn's calls one after another.
    """

    __slots__ = ("_count", "_last")

    def __init__(self) -> None:
        self._last: tuple[str, str, str] | None = None  # (call digest, reason, result digest)
        self._count = 0

    def refusal(self, name: str, arguments: Any) -> str | None:
        """What the model is told instead of running `name`, or ``None`` when the call runs.

        Refused only when this exact call is the one the streak is about and the streak has reached
        `LIMIT`. A refusal here changes nothing: the streak stands, so every further identical call
        in the turn is refused the same way, and the first different one is run and ends it.
        """
        if self._count < LIMIT or self._last is None:
            return None
        call = _call(name, arguments)
        if call is None or call != self._last[0]:
            return None
        return notice(name, self._count)

    def record(self, name: str, arguments: Any, reason: str | None, text: str) -> None:
        """Note how a call that ran (or that the engine refused for its own reason) came out.

        `reason` is the ``tool end`` line's: ``None`` for a call that did its work, which ends any
        streak, as does a transient fault or a call with no digest: neither can be part of one.
        `text` is what the model was handed back.
        """
        call = _call(name, arguments)
        if reason is None or reason in RETRYABLE_REASONS or call is None:
            self._last, self._count = None, 0
            return
        outcome = (call, reason, _digest(text))
        if outcome == self._last:
            self._count += 1
        else:
            self._last, self._count = outcome, 1


def notice(name: str, count: int) -> str:
    """The result a refused repeat hands the model, in place of the one it has already had.

    Deliberately **not** the original error again: the model has read it `count` times already, and
    repeating it is the thing that failed. It says plainly what happened, that the call will not
    run again this turn, and what to do instead, naming `messages` as the way to tell anyone.
    """
    return (
        f"Error: {name!r} was not run, and nothing was sent. This exact call, with these same "
        f"arguments, has already been refused {count} times in a row with the same error, so it "
        f"will not be run again in this turn: making it again the same way is very unlikely to "
        f"change the answer. Read that error once more and change the arguments to fix what it "
        f"names, or take another approach. "
        f"If you cannot, and it matters to anyone, say what went wrong on a timeline with the "
        f"`messages` tool, then go on with the rest of your work."
    )


def _call(name: str, arguments: Any) -> str | None:
    """The digest of one call: the tool's name and its arguments' canonical JSON — or ``None``.

    ``None`` for arguments with no canonical form: keys JSON cannot sort, a structure that loops, or
    one nested past the interpreter's recursion limit. Such a call is never part of a streak, so it
    is never refused here; this runs outside `Engine._dispatch`'s error net, so it must not raise.
    """
    try:
        canonical = json.dumps(
            arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=repr
        )
    except (TypeError, ValueError, RecursionError):
        return None
    return _digest(f"{name}\0{canonical}")


def _digest(text: str) -> str:
    """A short, stable stand-in for `text`, so a streak holds no copy of a call's arguments."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
