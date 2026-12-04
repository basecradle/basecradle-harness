"""Each section's `reading_version` moves when, and only when, what it reads changes (issue #1062).

The fleet's release check compares the definition a wheel carries with what each fleet server's
scrub block was written for. Most of what a section reads is stated in ``docs/secret-shapes.md``,
not in a field, so a release that changed only a reading looked, field by field, like the one
before it. The number is the answer, and these tests bind it to two records
(``tests/data/secret-shape-readings.json``, written by ``scripts/record_secret_shape_readings.py``):
the section's fields, and what `scrub` writes for the section's proof cases, taken from the
redaction tests and from the readings the page states.

**What this catches**: a field changed, or any proof case read differently, under an unchanged
number; a number moved with no field or case changed or added there; a section with no number, or
no record. **What it cannot**: a reading changed where no proof case reaches (a case added with the
change, read the new way, is recorded as it is now); a recorded entry rewritten by hand rather than
by the script; and which section a change belongs to, since a case is read by the whole `scrub`, so
a reading of one section that changes a case filed under another fails that one too (each case was
chosen to be read by its own section alone, which makes this rare, never impossible).
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

from basecradle_harness import _redaction

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "record_secret_shape_readings", ROOT / "scripts" / "record_secret_shape_readings.py"
)
readings = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(readings)

SHAPES = json.loads(readings.SHAPES.read_text(encoding="utf-8"))
RECORDS = json.loads(readings.RECORDS.read_text(encoding="utf-8"))


def test_every_section_carries_a_whole_reading_version():
    for name, section in readings.sections(SHAPES).items():
        number = section.get("reading_version")
        assert type(number) is int and number >= 1, f"{name}: reading_version {number!r}"


def test_every_section_has_proof_cases():
    for name in readings.sections(SHAPES):
        assert RECORDS["sections"][name]["cases"], f"{name} is bound to no proof case"


def test_the_records_hold_for_the_definition_as_it_is():
    assert readings.check(SHAPES, RECORDS) == []


def test_a_reading_changed_under_its_number_fails(monkeypatch):
    """The real proof: one section's reading changed in the code, its number left alone."""
    monkeypatch.setattr(_redaction, "_bearer_spans", lambda text: iter(()))
    errors = readings.check(SHAPES, RECORDS)
    assert errors
    assert all(error.startswith("bearer: what it reads changed") for error in errors)


def test_a_field_changed_under_its_number_fails():
    shapes = copy.deepcopy(SHAPES)
    shapes["bearer"]["minimum_token"] += 1
    assert any(e.startswith("bearer: its fields changed") for e in readings.check(shapes, RECORDS))


def test_a_note_is_not_a_reading():
    shapes = copy.deepcopy(SHAPES)
    shapes["bearer"]["note"] += " Reworded."
    assert readings.check(shapes, RECORDS) == []


def test_a_number_moved_with_nothing_to_show_fails_and_is_refused():
    shapes = copy.deepcopy(SHAPES)
    shapes["bearer"]["reading_version"] = 2
    errors = readings.check(shapes, RECORDS)
    assert errors == [
        (
            "bearer: reading_version moved to [2] with no field or case changed or added there;"
            " add a case that shows the change"
        )
    ]
    assert readings.record(shapes, copy.deepcopy(RECORDS)) == errors


def test_a_number_moved_with_its_reading_is_recorded_beside_the_old_one(monkeypatch):
    shapes, records = copy.deepcopy(SHAPES), copy.deepcopy(RECORDS)
    shapes["bearer"]["reading_version"] = 2
    monkeypatch.setattr(_redaction, "_bearer_spans", lambda text: iter(()))
    assert readings.record(shapes, records) == []
    assert readings.check(shapes, records) == []
    moved = [c for c in records["sections"]["bearer"]["cases"] if "2" in c["read"]]
    assert moved and all(c["read"]["1"] != c["read"]["2"] for c in moved)
    assert records["sections"]["markers"] == RECORDS["sections"]["markers"]


def test_recording_refuses_to_write_over_a_reading_at_the_same_number(monkeypatch):
    records = copy.deepcopy(RECORDS)
    monkeypatch.setattr(_redaction, "_bearer_spans", lambda text: iter(()))
    refusals = readings.record(SHAPES, records)
    assert refusals
    assert all("changed under reading_version 1; move the number first" in r for r in refusals)


def test_a_new_case_is_recorded_at_the_sections_number():
    records = copy.deepcopy(RECORDS)
    records["sections"]["bearer"]["cases"].append({"text": "Bearer Zq7Wv2Lp9Xc4 then"})
    assert readings.record(SHAPES, records) == []
    assert records["sections"]["bearer"]["cases"][-1]["read"] == {"1": "[redacted] then"}


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda s, r: s["bearer"].pop("reading_version"), "bearer: `reading_version` is None"),
        (
            lambda s, r: s["bearer"].update(reading_version=True),
            "bearer: `reading_version` is True",
        ),
        (lambda s, r: s.update(new_shape={"reading_version": 1}), "new_shape: a section with no"),
        (lambda s, r: r["sections"].update(gone={}), "gone: a record for a section"),
        (
            lambda s, r: r["sections"]["bearer"]["fields"].update({"5": "x"}),
            "bearer: recorded at [5]",
        ),
        (
            lambda s, r: r["sections"]["bearer"]["cases"].append({"text": "x", "read": {}}),
            "bearer: a case with no reading at 1",
        ),
    ],
    ids=["no-number", "a-bool", "unrecorded-section", "stale-record", "past-number", "unread-case"],
)
def test_every_other_disagreement_is_named(change, error):
    shapes, records = copy.deepcopy(SHAPES), copy.deepcopy(RECORDS)
    change(shapes, records)
    assert any(e.startswith(error) for e in readings.check(shapes, records))


def test_a_case_reads_the_one_configured_secret_and_no_other():
    """Every case is read with `CONFIGURED` alone, so a secret another test holds changes nothing."""
    assert readings.read(f"is {readings.CONFIGURED}") == "is [redacted]"


def test_the_page_states_the_rule():
    doc = (ROOT / "docs" / "secret-shapes.md").read_text(encoding="utf-8")
    assert "`reading_version`" in doc
    assert "moves its `reading_version` in the same pull request" in doc
