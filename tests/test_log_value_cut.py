"""A free-text value cut for a log line is never cut inside a token (issue #787).

`bounded` backs a cut off to the last character outside a ``[A-Za-z0-9_-]`` run, so an identifier, a
url's piece or a name is either whole on the line or absent, never a prefix that reads as another
one. These tests pin that rule at the shared cut, at every site that truncates a value, and at the
split of a record too long for the journal.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from basecradle_harness._exceptions import ProviderError, ProviderServerError
from basecradle_harness._observability import (
    LOG_FORMAT,
    MAX_VALUE,
    RECORD_BYTES,
    OneLineFormatter,
    _value,
    bounded,
    kv,
)
from basecradle_harness._report import STALL_DETAIL_CAP, stall_body, stall_detail

#: A fabricated token. It contains no ``z`` outside its first character, so "no ``z`` in the line"
#: means "no part of it is there".
TOKEN = "zq_Q7mT2vXk9LpR4sWn8YbC3dFh6JgK1aEe5Uo0"
#: Padding words carrying no ``z`` and no token character run longer than four.
PAD = "word " * 150


def _no_part_or_whole(rendered: str) -> bool:
    return TOKEN in rendered or "z" not in rendered


# --- the shared cut ------------------------------------------------------------------------------


def test_a_value_that_fits_is_returned_unchanged():
    assert bounded("short", 10) == "short"
    assert bounded("x" * 10, 10) == "x" * 10


def test_a_cut_inside_a_run_backs_off_to_the_run_start():
    assert bounded("error: abcdefghij", 12) == "error:…"


def test_a_cut_that_lands_on_a_boundary_keeps_the_whole_run():
    # The head is "error: abcd" and the next character is a space: the run is whole, so it stays.
    assert bounded("error: abcd and more", 12) == "error: abcd…"


@pytest.mark.parametrize("boundary", [" ", ".", '"', "{", "/", ":"])
def test_any_character_outside_the_run_is_a_boundary(boundary):
    assert bounded(f"head{boundary}{TOKEN}", 20) == f"head{boundary}".rstrip() + "…"


def test_a_value_that_is_one_run_past_the_bound_is_absent_never_half_a_token():
    assert bounded(TOKEN, 20) == ""
    assert kv(name="t", error=TOKEN * 10) == "name=t"  # an empty value is omitted


@pytest.mark.parametrize("cap", range(1, 60))
def test_the_result_never_exceeds_the_cap(cap):
    text = f"{PAD}{TOKEN} tail"
    assert len(bounded(text, cap)) <= cap


@pytest.mark.parametrize("cap", [0, -1])
def test_a_cap_with_no_room_returns_nothing(cap):
    assert bounded("abc", cap) == ""


def test_a_marker_longer_than_the_cap_returns_nothing():
    assert bounded("alpha beta", 3, marker=" […]") == ""


def test_a_custom_marker_is_counted_inside_the_cap():
    assert bounded("alpha beta gamma", 12, marker=" […]") == "alpha […]"


# --- kv: every offset, the issue's own case ------------------------------------------------------


@pytest.mark.parametrize("offset", range(MAX_VALUE + 2))
def test_kv_never_ships_part_of_a_token_at_any_cut_position(offset):
    """The token is walked across the 240-character bound one position at a time: whichever
    character the cut lands on, the line holds the whole token or none of it."""
    rendered = _value(PAD[:offset] + TOKEN + " tail")
    assert _no_part_or_whole(rendered), rendered


def test_a_long_value_with_word_boundaries_is_still_bounded_and_quoted():
    line = kv(error="the tool exploded " * 100)
    assert len(line) < MAX_VALUE + len('error=""')
    assert line.endswith('…"')


# --- the sites that cut a value bound for a log line ---------------------------------------------


def _stall_note(text: str) -> str:
    detail = stall_detail(ProviderServerError(text, status_code=502))
    return stall_body(item="your message", resumes=2, tool_calls=0, detail=detail)


def test_a_stall_note_never_quotes_part_of_a_token():
    """The note cuts the vendor's error where it is posted; the ``detail=`` of the ``wake stalled``
    line is cut by `kv`."""
    frame = len(_stall_note("e")) - 1
    assert "z" not in _stall_note("e")  # the note's own words, so a ``z`` is the token's
    for offset in range(STALL_DETAIL_CAP - 50, STALL_DETAIL_CAP + 2):
        note = _stall_note(PAD[:offset] + TOKEN)
        assert _no_part_or_whole(note), note
        assert len(note) <= frame + STALL_DETAIL_CAP


def test_a_stall_note_whose_quote_would_be_empty_says_why():
    assert "(last error: one too long to quote here)" in _stall_note(TOKEN * 20)


def test_the_vertex_inline_media_refusal_never_quotes_part_of_a_token():
    from basecradle_harness._google import GoogleProvider

    provider = GoogleProvider.__new__(GoogleProvider)
    provider._types = None  # the refusal raises before the SDK's types are touched
    media = type("Media", (), {"url": f"data:image/png;{'a.' * 20}{TOKEN},AAAA"})()
    with pytest.raises(ProviderError) as raised:
        provider._media_part(media)
    assert _no_part_or_whole(str(raised.value)), str(raised.value)


def test_the_anthropic_inline_image_refusal_never_quotes_part_of_a_token():
    from basecradle_harness._anthropic import _image_block

    image = type("Image", (), {"url": f"data:image/png;{'a.' * 20}{TOKEN},AAAA"})()
    with pytest.raises(ProviderError) as raised:
        _image_block(image)
    assert _no_part_or_whole(str(raised.value)), str(raised.value)


def test_an_unreadable_prune_watermark_never_quotes_part_of_a_token(tmp_path: Path):
    from basecradle_harness._wake import _PRUNED_THROUGH, ClaimStore

    store = ClaimStore(tmp_path)
    timeline = "019e7750-66ee-7f53-829f-13a8a710b6da"
    folder = store._folder(timeline, "messages")
    folder.mkdir(parents=True)
    (folder / _PRUNED_THROUGH).write_text("garbage " * 6 + TOKEN)
    with pytest.raises(ValueError) as raised:
        store.pruned_through(timeline, kind="messages")
    quoted = str(raised.value).split("does not hold a uuid:", 1)[1]  # past the tmp path
    assert _no_part_or_whole(quoted), quoted


# --- the split of a record past the journal's line -----------------------------------------------


def test_a_record_split_never_cuts_inside_a_token():
    """The token is walked across the first record's budget one position at a time."""
    formatter = OneLineFormatter(LOG_FORMAT)
    for offset in range(len(TOKEN) + 2):
        line = "note " + "x " * ((RECORD_BYTES - 50) // 2) + "y" * offset + " " + TOKEN + " end"
        record = logging.LogRecord("basecradle_harness", logging.INFO, __file__, 1, line, (), None)
        records = formatter.format(record).split("\n")
        assert len(records) == 2
        assert sum(TOKEN in part for part in records) == 1
        assert sum("z" in part for part in records) == 1
