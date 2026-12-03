"""A secret that spans lines is redacted whole (issue #1039).

Scrubbing raw text (memory, the session transcript, a capture file), a credential's quoted value
that spans lines kept every line after the first: the reading ends a quote still open at a record
break, because such a quote is prose far more often than a value. An agent's model had printed a
payment secret into its own transcript on this fleet, and it was a PEM private key (basecradle#934).

So two things are added, each only ever adding to what the scrub took before:

1. **A private key in its armor is a shape of its own** (`private_key_armor` in the file), taken
   whole wherever it stands and whoever named it; one that opens and never closes loses its BEGIN
   line and its body, and the text after the body is kept.
2. **A credential's value still inside a quote at a record break is read to its close**, when the
   close stands within `QUOTED_VALUE_LINES` lines; otherwise the reading stands exactly as it was.

Every value here is fabricated.
"""

from __future__ import annotations

import json
import logging
import time

import pytest

from basecradle_harness import _redaction
from basecradle_harness._memory import SqliteMemoryStore
from basecradle_harness._messages import Message, ToolCall
from basecradle_harness._observability import _flatten, kv
from basecradle_harness._redaction import (
    QUOTED_VALUE_LINES,
    REDACTED,
    REDACTED_VALUE,
    bounded,
    redact_credentials,
    redact_file,
    scrub,
    scrub_parts,
    stable_cut,
)
from basecradle_harness._session import _payload
from tests.test_redaction_gap import journal  # noqa: F401 - the fixture, by name

#: Fabricated body lines of a key's armor, 64 characters each, and a short last one.
LINES = [
    ("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCFabricatedArmorLine" + str(n) * 13)[:64] for n in range(5)
]
LAST = "Fabricated+Last/Line=="


def armor(label: str = "PRIVATE KEY", sep: str = "\n", lines: list[str] | None = None) -> str:
    body = [*(LINES if lines is None else lines), LAST]
    return sep.join([f"-----BEGIN {label}-----", *body, f"-----END {label}-----"])


KEY = armor()


def _no_body(written: str) -> None:
    for line in [*LINES, LAST]:
        assert line not in written, repr(written)


# --- the issue's text --------------------------------------------------------------------------


def test_the_issues_text_loses_its_whole_value_and_keeps_what_follows():
    text = 'PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----" next'
    assert scrub(text) == f"PRIVATE_KEY={REDACTED_VALUE} next"


# --- 1. the armor ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    [
        "PRIVATE KEY",
        "RSA PRIVATE KEY",
        "EC PRIVATE KEY",
        "DSA PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
        "PGP PRIVATE KEY BLOCK",
    ],
)
@pytest.mark.parametrize("sep", ["\n", "\r\n", "\\n", " "], ids=["lf", "crlf", "escaped", "flat"])
def test_a_closed_armor_goes_whole_whoever_named_it(label, sep):
    text = f"the key: {armor(label, sep)} and that is all"
    assert scrub(text) == f"the key: {REDACTED} and that is all"


def test_what_stands_between_an_armors_lines_goes_with_it():
    # Headers, a checksum, a blank line: whatever is between a BEGIN line and its END line.
    text = "\n".join(
        [
            "-----BEGIN RSA PRIVATE KEY-----",
            "Proc-Type: 4,ENCRYPTED",
            "DEK-Info: AES-128-CBC,0123456789ABCDEF",
            "",
            *LINES,
            "=AbCd",
            "-----END RSA PRIVATE KEY-----",
        ]
    )
    assert scrub(f"{text}\nok") == f"{REDACTED}\nok"


@pytest.mark.parametrize(
    "label", ["PUBLIC KEY", "RSA PUBLIC KEY", "CERTIFICATE", "PGP PUBLIC KEY BLOCK"]
)
def test_a_public_key_and_a_certificate_are_not_secrets(label):
    text = armor(label)
    assert scrub(text) == text


def test_an_armor_that_opens_and_never_closes_loses_its_body_and_keeps_the_text_after_it():
    # A reply cut off inside the key: the BEGIN line and every whole body line go, and the words
    # after the body are kept byte for byte.
    text = "\n".join(["-----BEGIN PRIVATE KEY-----", *LINES[:3], "and then the reply stopped."])
    assert scrub(text) == f"{REDACTED}\nand then the reply stopped."


@pytest.mark.parametrize(
    "text",
    [
        # A header's name opening a line of prose, with no body after it: the line is kept.
        "It opens with -----BEGIN PRIVATE KEY-----\nVersion: 2 of the guide explains it.\nkeep",
        # After a blank line, a line is never a header.
        "-----BEGIN PRIVATE KEY-----\n\nComment: a note after a blank line\nkeep",
    ],
)
def test_a_header_line_with_no_body_after_it_is_kept(text):
    head, _, rest = text.partition("-----BEGIN PRIVATE KEY-----")
    assert scrub(text) == f"{head}{REDACTED}{rest}"


def test_more_than_eight_headers_end_the_reading_at_the_begin_line():
    # The stated residual of a linear reading: a cut armor with nine headers keeps its body.
    headers = "\n".join(f"Comment: line {n}" for n in range(9))
    text = "\n".join(["-----BEGIN PGP PRIVATE KEY BLOCK-----", headers, "", *LINES])
    assert scrub(text) == text.replace("-----BEGIN PGP PRIVATE KEY BLOCK-----", REDACTED)


def test_a_header_value_holding_a_backslash_is_still_read():
    # A Windows path in a long armor's header must not end the reading before the body.
    key, body = _pgp(27_000, "Comment: C:\\keys\\me.asc")
    written = scrub(key)
    for line in body.split("\n"):
        assert line not in written


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        # Only a real OpenPGP checksum (= and four base64 characters) lets one more line go.
        ("alpha beta gamma =a =b =c =d -----END PRIVATE KEY-----", "alpha beta gamma =a =b =c "),
        ("Title words here\n=====\n-----END PRIVATE KEY-----", "Title words here\n"),
        ("Padding ends with == -----END PRIVATE KEY-----", "Padding ends with "),
    ],
)
def test_the_checksum_rule_takes_one_line_and_no_chain(text, kept):
    assert scrub(text) == f"{kept}{REDACTED}"


def test_a_lone_begin_line_in_prose_costs_that_line_and_nothing_after_it():
    text = "A key opens with -----BEGIN PRIVATE KEY----- and is base64 after that."
    assert scrub(text) == f"A key opens with {REDACTED} and is base64 after that."


def test_an_armor_whose_end_is_past_the_bound_is_read_as_one_that_never_closed():
    # The END line is looked for within `maximum_length`; past it, the body is read line by line,
    # from both lines, so the key still goes, and the prose between them is kept.
    prose = "x " * (_redaction._ARMOR_REACH // 2)
    text = "\n".join(
        ["-----BEGIN PRIVATE KEY-----", LINES[0], prose, LINES[1], "-----END PRIVATE KEY-----"]
    )
    written = scrub(text)
    _no_body(written)
    assert prose.strip() in written


def test_an_armor_never_reaches_past_the_next_begin_line():
    # An armor cut off, and a whole one after it: the first loses its body, the second goes whole,
    # and the prose between them is kept.
    cut = "\n".join(["-----BEGIN PRIVATE KEY-----", LINES[0], "the rest was lost."])
    text = f"{cut}\nAnd the other one:\n{KEY}\nDone."
    assert scrub(text) == f"{REDACTED}\nthe rest was lost.\nAnd the other one:\n{REDACTED}\nDone."


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\\n", "\\r\\n", "\\\\n"], ids=repr)
def test_an_armor_that_closes_and_never_opened_loses_its_body(sep):
    # The resume of a reply whose saved fragment already lost its BEGIN line (issue #1020), its
    # line breaks raw, or escaped as a JSON string (once or twice) writes them.
    text = sep.join([*LINES[2:], LAST, "-----END PRIVATE KEY-----", "That is the key."])
    kept = "" if "\\" in sep else sep  # an escaped break after the armor goes with it
    assert scrub(text) == f"{REDACTED}{kept}That is the key."


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\\n", "\\r\\n"], ids=repr)
def test_an_armor_that_opens_and_never_closes_loses_its_body_whatever_breaks_its_lines(sep):
    text = sep.join(["-----BEGIN PRIVATE KEY-----", *LINES[:3], "and then the reply stopped."])
    kept = "" if "\\" in sep else sep  # an escaped break after the armor goes with it
    assert scrub(text) == f"{REDACTED}{kept}and then the reply stopped."


def test_a_key_resumed_inside_a_json_string_goes_whole_and_the_record_parses():
    record = json.dumps({"pem": KEY + "\n", "next": 1})
    for cut in range(len('{"pem": "') + 1, len(record) - len('", "next": 1}'), 23):
        written = "".join(scrub_parts([record[:cut], record[cut:]]))
        _no_body(written)
    assert json.loads(scrub(record)) == {"pem": REDACTED, "next": 1}
    tail = json.dumps({"pem": "\n".join([*LINES[1:], LAST, "-----END PRIVATE KEY-----", ""])})
    assert json.loads(scrub(tail)) == {"pem": REDACTED}


def _pgp(body_chars: int, header: str = "Comment: John Doe <john@example.com>") -> tuple[str, str]:
    run = "".join(LINES) * (body_chars // len("".join(LINES)) + 1)
    body = "\n".join(run[i : min(i + 64, body_chars)] for i in range(0, body_chars, 64))
    lines = ["-----BEGIN PGP PRIVATE KEY BLOCK-----", header, "", body, "=Ab3d"]
    return "\n".join([*lines, "-----END PGP PRIVATE KEY BLOCK-----"]), body


@pytest.mark.parametrize("body_chars", [3_000, 15_000, 30_000, 29_962, 60_000])
@pytest.mark.parametrize(
    "header", ["Comment: John Doe <john@example.com>", "Proc-Type: 4,ENCRYPTED"]
)
@pytest.mark.parametrize("form", ["lf", "crlf", "json-crlf"])
def test_an_armor_longer_than_the_bound_with_a_header_still_goes_whole(body_chars, header, form):
    # Past `maximum_length` the closed reading does not hold, so the other two read it: the BEGIN
    # line takes its headers and the body after them; the END line takes the checksum, the short
    # last line before it, and the body back to the bound. A CR LF, raw or escaped, is one break.
    key, body = _pgp(body_chars, header)
    text = f"key:\n{key}\nend"
    if form != "lf":
        text = text.replace("\n", "\r\n")
    if form == "json-crlf":
        text = json.dumps({"k": text})
    written = scrub(text)
    for line in body.split("\n"):
        assert line not in written
    if form == "lf":
        assert written.startswith("key:\n[redacted]") and written.endswith("\nend")


def test_a_lone_end_line_goes_with_the_word_before_it():
    # The stated cost: a word before a lone END line could be a key's last line.
    text = "The file ends with -----END PRIVATE KEY----- and a newline."
    assert scrub(text) == f"The file ends {REDACTED} and a newline."


def test_an_armor_in_a_json_string_leaves_the_record_parsing():
    record = json.dumps({"cmd": f"PRIVATE_KEY={KEY}\n", "other": "keep me"})
    written = scrub(record)
    _no_body(written)
    assert json.loads(written) == {"cmd": f"PRIVATE_KEY={REDACTED_VALUE}", "other": "keep me"}
    unnamed = json.dumps({"key": KEY + "\n", "other": "keep me"})
    assert json.loads(scrub(unnamed)) == {"key": REDACTED, "other": "keep me"}


# --- 2. a quoted value across lines ------------------------------------------------------------


def test_a_quoted_value_that_closes_on_a_later_line_goes_whole():
    text = 'DB_PASSWORD="first line\nsecond line\nthird" and the rest'
    assert scrub(text) == f"DB_PASSWORD={REDACTED_VALUE} and the rest"


def test_prose_after_a_quote_that_never_closes_is_kept_byte_for_byte():
    text = "PASSWORD='hunter2hunter2\nThe rest of the reply.\nAnd more of it."
    assert scrub(text) == f"PASSWORD={REDACTED_VALUE}\nThe rest of the reply.\nAnd more of it."


@pytest.mark.parametrize(
    "text",
    [
        # An apostrophe inside a word of later prose is not the value's close.
        "I exported PASSWORD='temp123\n" + "a note\n" * 90 + "That's all.\nTail kept?",
        "Set GH_TOKEN=don't know yet\nI'll ask @john.",
        'API_KEY="abc was wrong.\nLater @john said "fine".\nkeep this',
    ],
)
def test_a_quote_that_closes_inside_a_word_of_prose_closes_nothing(text):
    head, _, rest = text.partition("\n")
    name = head[: head.index("=") + 1].split()[-1]
    assert scrub(text) == f"{head[: head.index(name)]}{name}{REDACTED_VALUE}\n{rest}"


VALUE = "K9xq3Lm2Np8Rt5Vw\nZr7Tq2Wv9Xy4Bc6D"


@pytest.mark.parametrize(
    "text",
    [
        f'Set API_TOKEN="{VALUE}". Then restart.',
        f'Run `API_TOKEN="{VALUE}"` now.',
        f'API_TOKEN="{VALUE}">out.txt',
        f"API_TOKEN=\"{VALUE}\"'tail' x",
        f'<API_TOKEN="{VALUE}">',
        f'API_TOKEN="{VALUE}"#comment',
        f'API_TOKEN="{VALUE}"\\',
    ],
)
def test_a_close_any_character_but_a_word_character_follows_closes_the_value(text):
    # A value's close is followed by a period, a backtick, a redirect, another quoted piece: none
    # of them keeps the lines the value spans (the review of the second commit).
    written = scrub(text)
    assert "Zr7Tq2Wv9Xy4Bc6D" not in written and "K9xq3Lm2Np8Rt5Vw" not in written


def test_a_value_closed_across_lines_takes_the_rest_of_its_word():
    # The shell reads a quoted piece glued to the close as more of the same value.
    assert scrub(f"API_TOKEN=\"{VALUE}\"'tail' next") == f"API_TOKEN={REDACTED_VALUE} next"


def test_a_quote_closed_before_the_break_is_not_read_on():
    # The quote closed on its own line, so the apostrophe on the next is prose, not its close.
    text = "PASSWORD='abc'\nI think it's fine\nmore"
    assert scrub(text) == f"PASSWORD={REDACTED_VALUE}\nI think it's fine\nmore"


def test_only_a_lone_quote_open_at_the_break_is_read_on():
    # A quote inside an opener (a parenthesis, `$(`) is a word's text, not a value's quote, and
    # an apostrophe in the prose after it must not close it.
    text = "A_TOKEN=(can't say\nThe users' accounts.\nok"
    assert scrub(text) == f"A_TOKEN={REDACTED_VALUE}\nThe users' accounts.\nok"


def test_a_marker_the_scrub_wrote_reads_back_as_itself():
    # The value is the marker already; a quote after it is not the value's, so a second scrub
    # does not read it on across the line.
    text = 'A_TOKEN=\t`  \x00"\r\x1b"'
    once = scrub(text)
    assert once == f'A_TOKEN={REDACTED_VALUE}\x00"\r\x1b"'
    assert scrub(once) == once


@pytest.mark.parametrize("brk", ["\n", "\r\n", "\r", "\x00", "\u2028"], ids=repr)
def test_the_cap_counts_lines_whatever_breaks_them(brk):
    def text(lines: int) -> str:
        return 'A_TOKEN="a' + (brk + "x") * (lines - 2) + brk + '" kept'

    assert scrub(text(QUOTED_VALUE_LINES)) == f"A_TOKEN={REDACTED_VALUE} kept"
    past = scrub(text(QUOTED_VALUE_LINES + 1))  # past the cap: the reading as it always was
    assert past.startswith(f"A_TOKEN={REDACTED_VALUE}{brk}x{brk}") and past.endswith('" kept')


def test_the_router_reading_is_untouched():
    # `redact_credentials` is the router's reading, byte for byte (tests/router_reading.py).
    text = 'A_TOKEN="spans\na line" tail'
    assert redact_credentials(text) == f'A_TOKEN={REDACTED_VALUE}\na line" tail'


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        # The review of #1039: an extended value must never change how a later name is read.
        ("NOTE_TOKEN='pending\nWIFI_PASSPHRASE= 'correct horse battery staple'\n", "horse"),
        ('B_TOKEN="x\nA_TOKEN="multi line secret\nsecond line SECRET\nthird" next', "SECRET"),
        ("KEY=-----BEGIN PRIVATE KEY-----'KEY=x-apikey: (' SECRET123", "SECRET123"),
    ],
)
def test_nothing_the_scrub_took_before_is_kept(text, secret):
    assert secret not in scrub(text)


# --- every path that writes raw text down ------------------------------------------------------

NAMED = f'PRIVATE_KEY="{KEY}"'


@pytest.mark.parametrize("text", [NAMED, KEY], ids=["named", "unnamed"])
def test_a_fact_the_memory_tool_stores(text, tmp_path):
    store = SqliteMemoryStore(tmp_path / "memory.db")
    try:
        store.write("deploy", f"the key is {text} for prod")
        _no_body(store.read("deploy"))
        _no_body((tmp_path / "memory.db").read_bytes().decode("latin-1"))
    finally:
        store.close()


@pytest.mark.parametrize("text", [NAMED, KEY], ids=["named", "unnamed"])
def test_the_session_transcript(text):
    call = ToolCall(id="c1", name="shell", arguments={"command": f"export {text}"})
    messages = [
        Message.user(f"install {text}"),
        Message.assistant(content=f"Installing {text} now.", tool_calls=[call]),
        Message(role="tool", content=f"ran: export {text}", tool_call_id="c1"),
    ]
    _no_body(_payload(messages))


@pytest.mark.parametrize("text", [NAMED, KEY], ids=["named", "unnamed"])
@pytest.mark.parametrize("name", ["console.log", "page.json"])
def test_a_text_file_a_tool_saved(text, name, tmp_path):
    capture = tmp_path / name
    content = json.dumps({"log": text}) if name.endswith(".json") else f"[info] {text}\n"
    capture.write_text(content, encoding="utf-8")
    redact_file(capture)
    _no_body(capture.read_text(encoding="utf-8"))


@pytest.mark.parametrize("text", [NAMED, KEY], ids=["named", "unnamed"])
def test_a_fields_value_on_its_log_line(text, journal):  # noqa: F811 - the fixture
    logging.getLogger("basecradle_harness.test").info("tool said %s", kv(output=text))
    _no_body(journal())


@pytest.mark.parametrize("text", [NAMED, KEY], ids=["named", "unnamed"])
def test_a_reply_held_in_pieces_cut_inside_the_key(text):
    for cut in range(len("PRIVATE_KEY="), len(text), 37):
        _no_body("".join(scrub_parts([text[:cut], text[cut:]])))


# --- a fixed point, and linear -----------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        NAMED + " next",
        KEY,
        f"{KEY[:200]} cut off",
        f"rest {KEY[120:]} ok",
        json.dumps({"k": KEY + "\n", "o": 1}),
        "PASSWORD='a\nb' c",
        _flatten(NAMED),
    ],
)
def test_a_second_scrub_changes_nothing(text):
    once = scrub(text)
    assert scrub(once) == once
    head, tail = stable_cut(once, len(once) // 2, len(once) // 2)
    excerpt = once[:head] + once[tail:]
    assert scrub(excerpt) == excerpt
    cut = bounded(once, max(len(once) - 5, 1))
    assert scrub(cut) == cut


def test_every_new_reading_is_linear():
    started = time.monotonic()
    for text in (
        "-----BEGIN PRIVATE KEY-----" * 20_000,
        "-----END PRIVATE KEY-----" * 20_000,
        "-----BEGIN PRIVATE KEY-----\n" + (LINES[0] + "\n") * 6_000,
        (LINES[0] + "\n") * 6_000 + "-----END PRIVATE KEY-----",
        "\\" * 100_000 + "-----END PRIVATE KEY-----",
        "-----BEGIN " + "A " * 100_000,
        'A_TOKEN="x\n' * 20_000,
        "A_TOKEN='x\n" * 20_000,
        'A_TOKEN="' + "y" * 200_000,
        "A_TOKEN= (" * 30_000,
        'A_TOKEN="a\n' + "b" * 200_000 + "\n" * 99 + '"',
        "\nComment: -----BEGIN PRIVATE KEY-----" * 20_000,
        "\\nComment: -----BEGIN PRIVATE KEY-----" * 20_000,
        "-----BEGIN PRIVATE KEY-----" + "\nComment: x" * 50_000,
        "=AbCd\n" * 40_000 + "-----END PRIVATE KEY-----",
    ):
        scrub(text)
        bounded(text, len(text) - 1)
    assert time.monotonic() - started < 10.0
