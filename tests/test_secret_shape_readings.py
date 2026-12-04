"""Each section's `reading_version` moves when, and only when, what it reads changes (issue #1062).

The fleet's release check compares the definition a wheel carries with what each fleet server's
scrub block was written for. Most of what a section reads is stated in ``docs/secret-shapes.md``,
not in a field, so a release that changed only a reading looked, field by field, like the one
before it. The number is the answer, and these tests bind it to two records
(``tests/data/secret-shape-readings.json``, written by ``scripts/record_secret_shape_readings.py``):
the section's fields but its prose, and what `scrub` writes for the section's proof cases, derived
from the redaction tests' inputs and from the readings the page states.

**What this catches**: a field changed, or any proof case read differently, under an unchanged
number; a number moved with no field or case changed or added at it; a number moved back; a section
with no number, or no record; a record this module did not write. **What it cannot**: a reading
changed where no proof case reaches; a case removed, or an entry rewritten by hand; a number moved
beside a new case that the old code read the same way, which is taken as moved for it; and which
section a change belongs to, since a case is read by the whole `scrub`. Each case was chosen so
that removing any other section's reading leaves it as it was, so a change filed under the wrong
section is rare, never impossible.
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

#: The section the tests of the rule itself move, and its number now and one past it: read from the
#: file, so moving the section's real number never breaks a test of the rule.
NOW = SHAPES["bearer"]["reading_version"]
NEXT = NOW + 1


def _no_bearer(monkeypatch):
    """One section's reading changed in the code: the bearer rule takes nothing."""
    monkeypatch.setattr(_redaction, "_bearer_spans", lambda text: iter(()))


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
    _no_bearer(monkeypatch)
    errors = readings.check(SHAPES, RECORDS)
    assert any(error.startswith("bearer: what it reads changed under") for error in errors)
    assert all(error.startswith("bearer: ") for error in errors), errors


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.setattr(_redaction, "CONFIGURED_VALUE_FLOOR", 10**6),
        lambda m: m.setattr(_redaction, "names_a_credential", lambda name: False),
    ],
    ids=["the-floor", "which-names-count"],
)
def test_the_configured_values_are_read_at_their_source(monkeypatch, change):
    """A change inside `configured_values` itself is a change to what its section reads."""
    change(monkeypatch)
    errors = readings.check(SHAPES, RECORDS)
    assert errors and all(error.startswith("configured_values: ") for error in errors), errors


def test_a_case_is_read_in_its_own_environment_holding_no_other_secret(monkeypatch):
    monkeypatch.setenv("JOHN_API_KEY", "Lp8Xc3Rb6NsHj4Ke9Tm2Zq7Wv5")
    assert readings.read("is Lp8Xc3Rb6NsHj4Ke9Tm2Zq7Wv5") == "is Lp8Xc3Rb6NsHj4Ke9Tm2Zq7Wv5"
    assert readings.read(f"is {readings.CONFIGURED}") == "is [redacted]"


def test_a_field_changed_under_its_number_fails():
    shapes = copy.deepcopy(SHAPES)
    shapes["bearer"]["minimum_token"] += 1
    errors = readings.check(shapes, RECORDS)
    assert any(error.startswith("bearer: its fields changed") for error in errors)


@pytest.mark.parametrize(
    "reword",
    [
        lambda s: s["bearer"].update(note=s["bearer"]["note"] + " Reworded."),
        lambda s: s["vendor_keys"]["rules"][0].update(vendors="OpenAI and the rest"),
    ],
    ids=["a-note", "a-rules-vendors"],
)
def test_prose_is_not_a_reading(reword):
    shapes = copy.deepcopy(SHAPES)
    reword(shapes)
    assert readings.check(shapes, RECORDS) == []


def test_a_number_moved_with_nothing_to_show_fails_and_is_not_recorded():
    shapes, records = copy.deepcopy(SHAPES), copy.deepcopy(RECORDS)
    shapes["bearer"]["reading_version"] = NEXT
    expected = (
        f"bearer: reading_version moved to {NEXT} with no field or case changed or added there;"
        " add a case that shows the change"
    )
    assert readings.check(shapes, RECORDS) == [expected]
    assert readings.record(shapes, records) == [expected]


def test_a_number_moved_far_is_named_as_one_range():
    shapes = copy.deepcopy(SHAPES)
    shapes["bearer"]["reading_version"] = 10**9
    assert any(f"moved to {NEXT}..{10**9} with" in e for e in readings.check(shapes, RECORDS))


def test_a_number_moved_with_its_reading_is_recorded_beside_the_old_one(monkeypatch):
    shapes, records = copy.deepcopy(SHAPES), copy.deepcopy(RECORDS)
    shapes["bearer"]["reading_version"] = NEXT
    _no_bearer(monkeypatch)
    assert readings.record(shapes, records) == []
    assert readings.check(shapes, records) == []
    moved = [c for c in records["sections"]["bearer"]["cases"] if str(NEXT) in c["read"]]

    def before(read):
        return read[str(max(int(number) for number in read if int(number) < NEXT))]

    assert moved and all(before(c["read"]) != c["read"][str(NEXT)] for c in moved)
    others = {name: rec for name, rec in records["sections"].items() if name != "bearer"}
    assert others == {n: r for n, r in RECORDS["sections"].items() if n != "bearer"}


def test_recording_a_changed_reading_under_its_number_writes_over_nothing(monkeypatch):
    records = copy.deepcopy(RECORDS)
    _no_bearer(monkeypatch)
    refusals = readings.record(SHAPES, records)
    assert any(f"what it reads changed under reading_version {NOW}" in r for r in refusals)
    assert records == RECORDS


def test_a_number_already_recorded_at_takes_no_later_change(monkeypatch):
    # Once a number has entries, an older case read differently since is a change under that
    # number: refused, never recorded as if the number had moved for it.
    shapes, records = copy.deepcopy(SHAPES), copy.deepcopy(RECORDS)
    shapes["bearer"]["reading_version"] = NEXT
    records["sections"]["bearer"]["cases"].append({"text": "Bearer Zq7Wv2Lp9Xc4 then"})
    assert readings.record(shapes, records) == []
    recorded = copy.deepcopy(records)
    _no_bearer(monkeypatch)
    refusals = readings.record(shapes, records)
    assert any(f"what it reads changed under reading_version {NEXT}" in r for r in refusals)
    assert records == recorded


def test_a_number_moved_back_is_refused():
    shapes, records = copy.deepcopy(SHAPES), copy.deepcopy(RECORDS)
    records["sections"]["bearer"]["fields"][str(NEXT)] = "an entry from a later number"
    records["sections"]["bearer"]["cases"].append({"text": "Bearer Zq7Wv2Lp9Xc4 then"})
    refusals = readings.record(shapes, records)
    assert any(r.startswith(f"bearer: recorded at [{NEXT}], past") for r in refusals)


def test_a_new_case_is_recorded_at_the_sections_number():
    records = copy.deepcopy(RECORDS)
    records["sections"]["bearer"]["cases"].append({"text": "Bearer Zq7Wv2Lp9Xc4 then"})
    assert readings.record(SHAPES, records) == []
    assert records["sections"]["bearer"]["cases"][-1]["read"] == {str(NOW): "[redacted] then"}


def _case(records, case):
    records["sections"]["bearer"]["cases"].append(case)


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
            lambda s, r: r["sections"]["bearer"]["fields"].update({str(NOW + 3): "x"}),
            f"bearer: recorded at [{NOW + 3}]",
        ),
        (
            lambda s, r: _case(r, {"text": "x", "read": {}}),
            f"bearer: a case with no reading at {NOW}",
        ),
        (lambda s, r: _case(r, {"read": {"1": "x"}}), "bearer: a case with no `text`"),
        (lambda s, r: _case(r, {"text": "x", "read": "x"}), "bearer: a case whose `read` is no"),
        (lambda s, r: _case(r, {"text": "x", "read": {"v2": "x"}}), "bearer: recorded under 'v2'"),
        (lambda s, r: _case(r, {"text": "x", "read": {"01": "x"}}), "bearer: recorded under '01'"),
        (lambda s, r: _case(r, {"text": "x", "read": {"0": "x"}}), "bearer: recorded under '0'"),
        (lambda s, r: r["sections"]["bearer"].pop("cases"), "bearer: a record with no `cases`"),
    ],
    ids=[
        "no-number",
        "a-bool",
        "unrecorded-section",
        "stale-record",
        "past-number",
        "unread-case",
        "no-text",
        "read-not-a-history",
        "a-word-key",
        "a-leading-zero",
        "a-zero",
        "no-cases",
    ],
)
def test_every_other_disagreement_is_named(change, error):
    shapes, records = copy.deepcopy(SHAPES), copy.deepcopy(RECORDS)
    change(shapes, records)
    assert any(e.startswith(error) for e in readings.check(shapes, records))
    if error.startswith(("new_shape:", "bearer: a case with no reading")):
        return  # what recording is for: it reads the section, or the case, and the check holds
    assert any(e.startswith(error) for e in readings.record(shapes, copy.deepcopy(records)))


def test_the_page_states_the_rule():
    doc = (ROOT / "docs" / "secret-shapes.md").read_text(encoding="utf-8")
    assert "`reading_version`" in doc
    assert "moves its `reading_version` in the same pull request" in doc
