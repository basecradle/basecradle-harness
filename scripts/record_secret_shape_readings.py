#!/usr/bin/env python3
"""Binds each section's `reading_version` to what that section reads (issue #1062).

Every section of ``data/secret-shapes.json`` carries a `reading_version`, a whole number that
moves when, and only when, what that section reads changes. The fleet's release check keys its
list of reviewed definitions on it, so a reading changed under an unchanged number is a reading no
fleet server is ever checked against. This module holds the number to two records, kept in
``tests/data/secret-shape-readings.json`` and checked by ``tests/test_secret_shape_readings.py``:

- **the section's fields**, as a digest of every field but its `note` and its `reading_version`;
- **its proof cases**, texts taken from the redaction tests and from the readings
  ``docs/secret-shapes.md`` states, each with what `scrub` writes for it.

Each record is keyed by the `reading_version` it was first true at, and a new key is written only
when the record changes, so a case reads ``{"1": "…", "3": "…"}`` when its reading moved at 3.
Checked, the records say:

- **when**: what the section reads now (its fields' digest, and `scrub`'s output for every case) is
  the record's newest entry at or below the section's number. A change to either under an
  unchanged number fails, naming the section and the case.
- **only when**: every number from 2 up to the section's own is the key of a changed field digest,
  a changed case, or a case first recorded at that number. A number moved with nothing to show for
  it fails.

Recording (this script, run with no argument) adds what is new: a case without a reading gets one
at the section's number, and a changed field digest or case gets a new entry there. It never writes
over an entry at the section's number that no longer holds (move the number first), never rewrites
an older one, never records a case read differently at a number an earlier recording already
wrote (that is a change under an unchanged number), and writes nothing while `check` would still fail (a number moved with nothing to show
for it: add a case that shows the change). A reading refined again in the pull request that moved
its number finds that number's entries already written: restore the records from ``main`` and record
again, so a pull request moves a number once.

Every case is read by the whole `scrub`, in an environment of its own (`ENVIRONMENT`), so the
agent's configured secrets are read where `configured_values` reads them.

Usage:
    uv run scripts/record_secret_shape_readings.py           # record, then check
    uv run scripts/record_secret_shape_readings.py --check   # check only
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import importlib.util
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
SHAPES = SRC / "basecradle_harness" / "data" / "secret-shapes.json"
RECORDS = ROOT / "tests" / "data" / "secret-shape-readings.json"

#: The agent's configured secret every case is read with, fabricated.
CONFIGURED = "Kq7vZt2Wm9LpXc4RbN8sYdHjQe5UaF3G"
#: A credential-named value under the bare-match floor, which a bare match must keep.
SHORT = "Zr8Lq2Vx9Tm"
#: A value as long as a key under a name that names no credential, which a bare match must keep.
UNNAMED = "Wm3Tq8Lp2Xc7Rb4NsYdHj9Ke5"
#: A credential-named value carrying the trailing newline an ``agent.env`` line can leave.
PADDED = "Hj4Ke9Tm2Zq7Wv5Lp8Xc3Rb6Ns"

#: The whole environment every case is read in, so `configured_values` is read at its source (which
#: names count, the floor, the strip) and nothing else the process holds changes what a case reads.
ENVIRONMENT = {
    "NOVA_API_KEY": CONFIGURED,
    "NOVA_SHORT_TOKEN": SHORT,
    "NOVA_SETTING": UNNAMED,
    "NOVA_PADDED_SECRET": PADDED + "\n",
}

#: Fields that are no reading, at any depth: prose (a `note`, a rule's `vendors`) and the number.
NOT_READINGS = frozenset({"note", "vendors", "reading_version"})

#: A record's key: a `reading_version`, written as a whole number from 1 with no leading zero.
_KEY = re.compile("[1-9][0-9]*")


def sections(shapes: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Every section of the definition: each top-level field whose value is an object."""
    return {name: value for name, value in shapes.items() if isinstance(value, dict)}


def _readings(value: Any) -> Any:
    """`value` without the fields `NOT_READINGS` names, at any depth."""
    if isinstance(value, dict):
        return {k: _readings(v) for k, v in value.items() if k not in NOT_READINGS}
    if isinstance(value, list):
        return [_readings(item) for item in value]
    return value


def fields_digest(section: Mapping[str, Any]) -> str:
    """The sha256 of a section's fields but its prose and its number, serialized stably."""
    blob = json.dumps(_readings(section), sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("ascii")).hexdigest()


@functools.cache
def _redaction() -> ModuleType:
    """The harness's redaction module, always this tree's: a reading recorded from another install's
    code would bind the numbers to readings this tree does not have."""
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    module = importlib.import_module("basecradle_harness._redaction")
    if not Path(module.__file__).resolve().is_relative_to(SRC):
        raise RuntimeError(f"basecradle_harness is imported from {module.__file__}, not {SRC}")
    return module


def read(text: str) -> str:
    """What `scrub` writes for `text` in `ENVIRONMENT`, holding no other secret."""
    redaction = _redaction()
    with (
        mock.patch.dict(os.environ, ENVIRONMENT, clear=True),
        mock.patch.object(redaction, "known_secrets", list),
    ):
        return redaction.scrub(text)


def _newest(history: Mapping[str, Any], number: int) -> tuple[int, Any] | None:
    """A history's newest entry at or below `number`, with its key."""
    keys = [int(key) for key in history if int(key) <= number]
    return (max(keys), history[str(max(keys))]) if keys else None


def _malformed(name: str, record: Any) -> list[str]:
    """Every way a section's record is not one this module wrote."""
    if not isinstance(record, dict) or not isinstance(record.get("fields"), dict):
        return [f"{name}: a record with no `fields` history"]
    if not isinstance(record.get("cases"), list):
        return [f"{name}: a record with no `cases` list"]
    errors = []
    histories = [record["fields"]]
    for case in record["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("text"), str):
            errors.append(f"{name}: a case with no `text`: {case!r}")
        elif not isinstance(case.get("read", {}), dict):
            errors.append(f"{name}: a case whose `read` is no history: {case!r}")
        else:
            histories.append(case.get("read", {}))
    for key in sorted({key for history in histories for key in history}):
        if not _KEY.fullmatch(key):
            errors.append(f"{name}: recorded under {key!r}, which is no reading_version")
    return errors


def _number(name: str, section: Mapping[str, Any]) -> tuple[int | None, list[str]]:
    number = section.get("reading_version")
    if type(number) is not int or number < 1:
        return None, [
            f"{name}: `reading_version` is {number!r}, where a whole number from 1 is due"
        ]
    return number, []


def check(shapes: Mapping[str, Any], records: Mapping[str, Any]) -> list[str]:
    """Every way the records and the definition disagree about the sections' numbers."""
    errors: list[str] = []
    defined, recorded = sections(shapes), records.get("sections", {})
    for name in sorted(set(defined) - set(recorded)):
        errors.append(f"{name}: a section with no record; run {Path(__file__).name}")
    for name in sorted(set(recorded) - set(defined)):
        errors.append(f"{name}: a record for a section the definition no longer has")
    for name in sorted(set(defined) & set(recorded)):
        errors += _check_section(name, defined[name], recorded[name])
    return errors


def _check_section(name: str, section: Mapping[str, Any], record: Any) -> list[str]:
    number, errors = _number(name, section)
    errors += _malformed(name, record)
    if errors:
        return errors
    histories = [record["fields"]] + [case.get("read", {}) for case in record["cases"]]
    shown = {int(key) for history in histories for key in history}
    if past := sorted(key for key in shown if key > number):
        errors.append(f"{name}: recorded at {past}, past its reading_version {number}")
    fields = _newest(record["fields"], number)
    if fields is None or fields[1] != fields_digest(section):
        errors.append(f"{name}: its fields changed under reading_version {number}")
    for case in record["cases"]:
        newest = _newest(case.get("read", {}), number)
        if newest is None:
            errors.append(f"{name}: a case with no reading at {number}: {case['text']!r}")
        elif (now := read(case["text"])) != newest[1]:
            errors.append(
                f"{name}: what it reads changed under reading_version {number}:"
                f" {case['text']!r} was read as {newest[1]!r} and is now read as {now!r}"
            )
    top = max((key for key in shown if key <= number), default=1)
    unshown = [str(n) for n in range(2, top + 1) if n not in shown]
    if number > top:
        unshown.append(str(top + 1) if number == top + 1 else f"{top + 1}..{number}")
    if unshown:
        errors.append(
            f"{name}: reading_version moved to {', '.join(unshown)} with no field or case changed"
            " or added there; add a case that shows the change"
        )
    if any("changed under" in error for error in errors):
        errors.append(f"{name}: move its reading_version, then run {Path(__file__).name}")
    return errors


def record(shapes: Mapping[str, Any], records: dict[str, Any]) -> list[str]:
    """Add what is new to `records` in place, and every refusal: when there is one, `records` is
    not to be written. A refusal is anything `check` would still find once the new is added."""
    refusals: list[str] = []
    recorded = records.setdefault("sections", {})
    for name, section in sorted(sections(shapes).items()):
        entry = recorded.setdefault(name, {"fields": {}, "cases": []})
        number, errors = _number(name, section)
        if errors := errors + _malformed(name, entry):
            refusals += errors
            continue
        targets = [(entry["fields"], fields_digest(section))]
        targets += [(case.setdefault("read", {}), read(case["text"])) for case in entry["cases"]]
        # A number already recorded at was moved by an earlier recording: a change found under it
        # now is a change under an unchanged number, left for `check` to refuse, never written as
        # if the number had moved for it.
        moved_now = str(number) not in {key for history, _ in targets for key in history}
        for history, now in targets:
            newest = _newest(history, number)
            if newest is None or (moved_now and newest[1] != now and newest[0] < number):
                history[str(number)] = now
    return refusals or check(shapes, records)


def main(argv: list[str]) -> int:
    shapes = json.loads(SHAPES.read_text(encoding="utf-8"))
    records = json.loads(RECORDS.read_text(encoding="utf-8"))
    if "--check" in argv:
        errors = check(shapes, records)
    elif not (errors := record(shapes, records)):
        records["sections"] = dict(sorted(records["sections"].items()))
        text = json.dumps(records, indent=1, ensure_ascii=True) + "\n"
        RECORDS.write_text(text, encoding="utf-8")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"{RECORDS.relative_to(ROOT)}: every section's reading_version holds")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
