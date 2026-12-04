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
at the section's number, and a changed field digest or case gets a new entry there. It refuses to
write over an entry at the section's number that no longer holds (move the number first), and to
move a number with nothing to show for it (add a case that shows the change). It never rewrites an
older entry.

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
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SHAPES = ROOT / "src" / "basecradle_harness" / "data" / "secret-shapes.json"
RECORDS = ROOT / "tests" / "data" / "secret-shape-readings.json"

#: The one configured secret every case is read with, fabricated, so `configured_values`' cases
#: have a value to find and no other secret the process holds can change what a case reads.
CONFIGURED = "Kq7vZt2Wm9LpXc4RbN8sYdHjQe5UaF3G"

#: A section's fields that are not a reading: its prose, and the number itself.
NOT_READINGS = frozenset({"note", "reading_version"})


def sections(shapes: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Every section of the definition: each top-level field whose value is an object."""
    return {name: value for name, value in shapes.items() if isinstance(value, dict)}


def fields_digest(section: Mapping[str, Any]) -> str:
    """The sha256 of a section's fields but its `note` and `reading_version`, serialized stably."""
    fields = {name: value for name, value in section.items() if name not in NOT_READINGS}
    blob = json.dumps(fields, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("ascii")).hexdigest()


@functools.cache
def _redaction() -> ModuleType:
    """The harness's redaction module, from this tree's ``src`` when it is not already importable."""
    if importlib.util.find_spec("basecradle_harness") is None:
        sys.path.insert(0, str(ROOT / "src"))
    return importlib.import_module("basecradle_harness._redaction")


def read(text: str) -> str:
    """What `scrub` writes for `text`, with `CONFIGURED` as the agent's one configured secret."""
    redaction = _redaction()
    with mock.patch.object(redaction, "configured_values", lambda: [CONFIGURED]):
        return redaction.scrub(text)


def _newest(record: Mapping[str, Any], number: int) -> tuple[int, Any] | None:
    """A record's newest entry at or below `number`, with its key."""
    keys = [int(key) for key in record if int(key) <= number]
    return (max(keys), record[str(max(keys))]) if keys else None


def _shown(record: Mapping[str, Any]) -> Iterator[int]:
    """The numbers a record shows a change at: each key, as every key is a first or a change."""
    return (int(key) for key in record)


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


def _check_section(name: str, section: Mapping[str, Any], record: Mapping[str, Any]) -> list[str]:
    number = section.get("reading_version")
    if type(number) is not int or number < 1:
        return [f"{name}: `reading_version` is {number!r}, where a whole number from 1 is due"]
    errors: list[str] = []
    entries = [record.get("fields", {})] + [
        case.get("read", {}) for case in record.get("cases", [])
    ]
    if past := sorted({key for entry in entries for key in _shown(entry) if key > number}):
        errors.append(f"{name}: recorded at {past}, past its reading_version {number}")
    fields = _newest(record.get("fields", {}), number)
    if fields is None or fields[1] != fields_digest(section):
        errors.append(
            f"{name}: its fields changed under reading_version {number}; move the number and record"
        )
    for case in record.get("cases", []):
        newest = _newest(case.get("read", {}), number)
        if newest is None:
            errors.append(f"{name}: a case with no reading at {number}: {case['text']!r}")
        elif (now := read(case["text"])) != newest[1]:
            errors.append(
                f"{name}: what it reads changed under reading_version {number}; move the number and"
                f" record. {case['text']!r} was read as {newest[1]!r} and is now read as {now!r}"
            )
    shown = {key for entry in entries for key in _shown(entry)}
    if unshown := [n for n in range(2, number + 1) if n not in shown]:
        errors.append(
            f"{name}: reading_version moved to {unshown} with no field or case changed or added"
            " there; add a case that shows the change"
        )
    return errors


def record(shapes: Mapping[str, Any], records: dict[str, Any]) -> list[str]:
    """Add what is new to `records` in place, and every refusal; nothing is written on a refusal."""
    refusals: list[str] = []
    recorded = records.setdefault("sections", {})
    for name, section in sorted(sections(shapes).items()):
        number = section.get("reading_version")
        if type(number) is not int or number < 1:
            refusals.append(f"{name}: `reading_version` is {number!r}; set a whole number from 1")
            continue
        entry = recorded.setdefault(name, {"fields": {}, "cases": []})
        targets = [(entry.setdefault("fields", {}), fields_digest(section), "its fields")]
        targets += [
            (case.setdefault("read", {}), read(case["text"]), repr(case["text"]))
            for case in entry.setdefault("cases", [])
        ]
        for history, now, what in targets:
            newest = _newest(history, number)
            if newest is not None and newest[1] == now:
                continue
            if newest is not None and newest[0] == number:
                refusals.append(
                    f"{name}: {what} changed under reading_version {number}; move the number first"
                )
                continue
            history[str(number)] = now
        recorded[name] = {"fields": entry["fields"], "cases": entry["cases"]}
    if not refusals:
        refusals = [error for error in check(shapes, records) if "moved to" in error]
    return refusals


def main(argv: list[str]) -> int:
    shapes = json.loads(SHAPES.read_text(encoding="utf-8"))
    records = json.loads(RECORDS.read_text(encoding="utf-8"))
    if "--check" not in argv:
        if refusals := record(shapes, records):
            print("\n".join(refusals), file=sys.stderr)
            return 1
        records["sections"] = dict(sorted(records["sections"].items()))
        RECORDS.write_text(
            json.dumps(records, indent=1, ensure_ascii=True) + "\n", encoding="utf-8"
        )
    if errors := check(shapes, records):
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"{RECORDS.relative_to(ROOT)}: every section's reading_version holds")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
