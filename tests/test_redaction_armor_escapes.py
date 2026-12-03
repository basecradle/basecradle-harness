"""A private key's armor read through JSON's escapes (issue #1053).

The armor (`private_key_armor`, issue #1039) is read line by line where one of its lines is
missing, and two shapes of JSON read short:

1. **Read back from an END line**, a body that starts just after an escape other than a line break
   (``x\\t…``, ``\\u00e9…``, ``\\b…``) started on the escape's letter, so the marker stood after a
   lone backslash and the line was no longer valid JSON. A line read back now never starts inside
   an escape.
2. **A body whose lines hold ``\\/``, or are joined by ``\\t``, was read forward only up to that
   point**, so the rest of a key cut off before its END line shipped. PHP's ``json_encode`` writes
   every ``/`` as ``\\/``, and base64 uses ``/``. An escaped ``/`` is now a body character (counted
   once), and an escaped whitespace character (``\\t``, ``\\f``, beside ``\\n`` and ``\\r``) a
   separator, in both directions.

Every value here is fabricated.
"""

from __future__ import annotations

import json
import random
import time

import pytest

from basecradle_harness._redaction import REDACTED, scrub

BEGIN = "-----BEGIN PRIVATE KEY-----"
END = "-----END PRIVATE KEY-----"

#: Fabricated body lines, 64 characters each, holding ``/`` and ``+`` as base64 does.
LINES = [
    (f"MIIEvQIBADANBgkqhkiG9w0BAQEF/AASC+Fabricated/Armor{n}Line/" + str(n) * 20)[:64]
    for n in range(5)
]
LAST = "Fabricated/Last+Line=="


def php(value: object) -> str:
    """`value` as PHP's ``json_encode`` writes it by default: every ``/`` escaped."""
    return json.dumps(value).replace("/", "\\/")


def _no_body(written: str) -> None:
    for line in [*LINES, LAST]:
        for fragment in (line, line.replace("/", "\\/")):
            for i in range(0, len(fragment) - 12, 6):
                assert fragment[i : i + 12] not in written, repr(written)


# --- 1. a line read back never starts inside an escape ------------------------------------------


@pytest.mark.parametrize(
    ("before", "kept"),
    [
        ("x\t", "x\t"),  # an escaped tab: a separator, and what stands before it is kept
        ("é", "é"),  # é: never a line starting on a digit of the escape
        ("\b", "\b"),  # \b: never a line starting on the escape's letter
        ('"', '"'),  # \": never a lone backslash
        # \\: and the body character after it is kept, the stated cost of reading every run of
        # backslashes alike: one level deeper, that character is an escape's letter.
        ("\\", "\\M"),
        ("/", ""),  # \/: a body character, so it goes with the line it is glued to
    ],
    ids=repr,
)
@pytest.mark.parametrize("dump", [json.dumps, php], ids=["json", "php"])
def test_a_body_read_back_from_its_end_line_leaves_the_record_parsing(before, kept, dump):
    value = before + "\n".join([*LINES, LAST, END]) + "\n"
    written = scrub(dump({"k": value, "next": 1}))
    _no_body(written)
    assert json.loads(written) == {"k": kept + REDACTED, "next": 1}


@pytest.mark.parametrize("before", ["x\t", "é", "\b", '"', "\\", "/"], ids=repr)
def test_the_same_holds_one_level_deeper(before):
    # JSON inside a JSON string: each escape is written again, its backslashes doubled.
    inner = json.dumps({"k": before + "\n".join([*LINES, LAST, END])})
    written = scrub(php({"log": inner}))
    _no_body(written)
    assert json.loads(json.loads(written)["log"])["k"].endswith(REDACTED)


def test_a_line_never_starts_on_an_escapes_letter_mid_body():
    # An escape that is no separator ends the body read back: the escape is kept whole, and the
    # line after it is the body's first.
    text = json.dumps("\n".join([LINES[0], "xé" + LINES[1], LINES[2], LAST, END]))
    written = scrub(text)
    assert json.loads(written) == f"{LINES[0]}\nxé{REDACTED}"


@pytest.mark.parametrize(
    ("escape", "kept"),
    [
        # A cut escape: the character in its digits' place is still its own.
        ("\\u00", "\\u00M"),
        ("\\u", "\\uM"),
        ("\\\\u00e9", "\\\\u00e9"),  # any depth
    ],
)
def test_a_cut_or_deep_unicode_escape_is_kept_whole(escape, kept):
    text = escape + "\\n".join([*LINES[:2], LAST, END])
    assert scrub(text) == kept + REDACTED


@pytest.mark.parametrize("before", ["x\t", "\u00e9", "x/"], ids=repr)
@pytest.mark.parametrize("dump", [json.dumps, php], ids=["json", "php"])
def test_a_body_read_back_to_its_full_reach_never_splits_an_escape_there(before, dump):
    # The reading back reaches `maximum_length` characters before the END line. Where an escape
    # straddles that point, the line still never starts inside it.
    from basecradle_harness._redaction import _ARMOR_REACH

    for shift in range(-6, 7):
        body = "A" * (_ARMOR_REACH - len(dump(before)) + 2 + shift)
        written = scrub(dump({"k": before + body + "\n" + END}))
        json.loads(written)  # raises if the escape was split
        assert body[:-64] not in written


# --- 2. an escaped slash is a body character, an escaped blank a separator ------------------------


@pytest.mark.parametrize("sep", ["\n", "\t", "\f", "\r\n"], ids=repr)
def test_a_key_a_php_sender_cut_off_goes_whole_and_the_text_after_it_is_kept(sep):
    value = sep.join([BEGIN, *LINES[:4], "the reply stopped here."])
    written = scrub(php({"k": value, "next": 1}))
    _no_body(written)
    after = "" if sep in "\n\r\n" else sep  # an escaped line break after the armor goes with it
    assert json.loads(written) == {"k": f"{REDACTED}{after}the reply stopped here.", "next": 1}


@pytest.mark.parametrize("sep", ["\n", "\t", "\f"], ids=repr)
def test_a_key_a_php_sender_wrote_without_its_begin_line_goes_whole(sep):
    value = sep.join(["the rest:", *LINES[1:], LAST, END])
    written = scrub(php({"k": value}))
    _no_body(written)
    assert json.loads(written) == {"k": f"the rest:{sep}{REDACTED}"}


@pytest.mark.parametrize("sep", ["\\t", "\\\\t", "\\f"], ids=repr)
def test_an_escaped_blank_separates_body_lines_at_any_depth(sep):
    forward = sep.join([BEGIN, *LINES[:3]]) + sep + "kept"
    assert scrub(forward) == f"{REDACTED}{sep}kept"
    back = "kept" + sep + sep.join([*LINES[:3], LAST, END])
    assert scrub(back) == f"kept{sep}{REDACTED}"


def test_an_escaped_backspace_is_no_separator():
    # A backspace is a control character, never a blank a writer joins lines with.
    text = "\\b".join([BEGIN, LINES[0], LINES[1]])
    assert scrub(text) == f"{REDACTED}\\b{LINES[0]}\\b{LINES[1]}"


def test_an_escaped_slash_counts_once_toward_the_shortest_body_line():
    fifteen = "ABCDEFGHIJKLM\\/\\/"  # 15 body characters, 17 written
    assert scrub(f"{BEGIN}\\n{fifteen}") == f"{REDACTED}{fifteen}"  # the \\n goes with the armor
    sixteen = "ABCDEFGHIJKLMN\\/\\/"
    assert scrub(f"{BEGIN}\\n{sixteen}") == REDACTED
    assert scrub(f"kept {fifteen}\\n{LAST}\\n{END}") == f"kept {fifteen}\\n{REDACTED}"
    assert scrub(f"kept {sixteen}\\n{LAST}\\n{END}") == f"kept {REDACTED}"


def test_an_escaped_slash_goes_whole_with_its_backslashes():
    # A run of backslashes before a slash goes with it, so nothing is left half-escaped.
    text = "\\\\\\/" + "\\n".join([*LINES[:2], LAST, END])
    assert scrub(text) == REDACTED


def test_an_openpgp_checksum_may_hold_an_escaped_slash():
    text = php("\n".join(["the rest:", *LINES[:2], "Ab\\/", "=Ab/d", END]))
    assert json.loads(scrub(text)) == f"the rest:\n{REDACTED}"


# --- every JSON string the armor sits in still parses -----------------------------------------------


#: Characters a JSON writer escapes, or not, around a key's body.
_AROUND = ['"', "\\", "/", "\t", "\b", "\f", "\n", "\x00", "\x1f", "é", " ", "x", "=", " "]


def _fragment(rng: random.Random) -> str:
    """A key's armor missing one of its lines, between random characters a writer escapes."""
    before = "".join(rng.choice(_AROUND) for _ in range(rng.randint(0, 4)))
    after = "".join(rng.choice(_AROUND) for _ in range(rng.randint(0, 4)))
    sep = rng.choice(["\n", "\r\n", "\t", "\f", " "])
    lines = [line.replace("/", rng.choice(["/", "/", "+"])) for line in LINES[: rng.randint(1, 4)]]
    if rng.random() < 0.5:
        return before + sep.join([BEGIN, *lines]) + after
    return before + sep.join([*lines, LAST, END]) + after


@pytest.mark.parametrize("seed", range(4))
def test_a_string_holding_a_key_missing_a_line_still_parses_whoever_wrote_it(seed):
    rng = random.Random(seed)
    writers = [
        json.dumps,
        lambda v: json.dumps(v, ensure_ascii=False),
        php,
        lambda v: php(json.dumps(v)),  # JSON in a JSON string, written by PHP
    ]
    for _ in range(500):
        value = _fragment(rng)
        for write in writers:
            written = scrub(write({"k": value}))
            json.loads(written)  # raises if the scrub left a broken escape


def test_every_escape_reading_is_linear():
    started = time.monotonic()
    for text in (
        "\\" * 100_000 + "/" + END,
        "\\" * 100_000 + "\\n" + END,
        BEGIN + "\\n" + "A" * 15 + "\\" * 100_000,
        BEGIN + "\\n" + "\\" * 100_000,
        "\\u" * 50_000 + END,
        "\\t" * 50_000 + END,
        ("\\/" * 20 + "\\t") * 5_000 + END,
        BEGIN + ("\\t" + "\\/" * 20) * 5_000,
        ("\\u00e9" + "A" * 20 + "\\n") * 5_000 + END,
    ):
        scrub(text)
    assert time.monotonic() - started < 10.0
