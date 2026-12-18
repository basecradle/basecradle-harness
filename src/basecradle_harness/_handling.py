"""A message's handling: what its delivery tells the wake about it (issue #1118).

The platform lets a message carry **handling instructions** for whoever receives its delivery. They
travel beside the message, never in the body its readers see. The router records them, one file per
item, and names the directory in the wake's environment (``BASECRADLE_HANDLING_DIR``):
``<item uuid>.json`` holds the delivery's ``handling`` object. No file means no handling, and the
variable unset means none for any item.

One instruction exists today, ``agent_auto_memory``. ``false`` marks a test message, and it turns off
**the automatic filing of that exchange and nothing else** (``@origin``, 2026-12-18): the wake does not
hand it to the memory provider (`_wake.WakeAgent._observe`), and the model is told so with the message
(`TEST_NOTICE`). The agent's own memory tools, recall, the reply and the bill are what they are for any
message. A key this module does not know is ignored.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from basecradle_harness._observability import kv

_log = logging.getLogger("basecradle_harness")

#: Where the router says it recorded the handling of the items it has delivered.
HANDLING_DIR_ENV = "BASECRADLE_HANDLING_DIR"

#: The one instruction a message can carry today.
_AUTO_MEMORY = "agent_auto_memory"

#: What the model reads on the line under a message whose handling turns automatic memory off. The
#: harness's own words, so it is part of no dialogue rendering and is never mined (issue #438). It says
#: "above" because a batch shows several messages, and only one of them may be the test.
TEST_NOTICE = (
    "(The platform marked the message above as a test. It will not be filed in your memory "
    "automatically. Your own memory tools work as usual.)"
)


def auto_memory_off(directory: str | Path | None, item: str, *, timeline: str) -> bool:
    """Whether ``item``'s handling turns off the automatic filing of its exchange.

    Only ``"agent_auto_memory": false`` does. A record that cannot be read, or is not what the
    platform sends, is no handling, with one WARNING: a test filed costs one drawer, and a real message
    left out would cost a memory. Never raises.
    """
    if not directory:
        return False
    try:
        record = json.loads((Path(directory) / f"{item}.json").read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError(f"expected an object, found {type(record).__name__}")
        value = record.get(_AUTO_MEMORY, True)
        if not isinstance(value, bool):
            raise ValueError(f"{_AUTO_MEMORY} is neither true nor false")
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError) as error:
        _log.warning(
            "handling unreadable %s",
            kv(item=item, timeline=timeline, error=f"{type(error).__name__}: {error}"),
        )
        return False
    return not value


def without_notice(text: str) -> str:
    """A rendered turn without the notice lines: what recall searches for when a turn is resumed."""
    return "\n".join(line for line in text.split("\n") if line != TEST_NOTICE)
