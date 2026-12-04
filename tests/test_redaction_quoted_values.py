"""A quoted or expanded ``x-api-key`` or ``api_key=`` value, redacted whole (issue #1055).

The header's and the assignment's own readings stop a value at its first blank, so a value its
label opened with a quote and that holds a blank (``x-api-key: "K9abc K9def"``), or one that opens
with a ``${…}`` holding one (``api_key=${DEFAULT K9…}``), shipped its tail: ``[redacted] K9def"``.
Two readings now stand beside each rule's own, the servers' readings of basecradle-router#564
(pull request 577), and the parity test below holds the harness's reading to end no earlier than
theirs on these shapes.

Every value here is fabricated.
"""

from __future__ import annotations

import json
import random
import re
import time

import pytest

from basecradle_harness import _redaction
from basecradle_harness._redaction import REDACTED, REDACTED_VALUE, scrub

# --- the servers' reading (basecradle-router#564) ----------------------------------------------
#
# The pieces of basecradle-router `tests/scrub_block.py` at `688e6e0` (the head of pull request 577,
# whose whole file's sha256 there is
# `1c3c799cc1dc090174f91449ec91724417a577bc987ca3ddce1151985a2ab154`) that read a quoted or an
# expanded value, as written there but for what Rust's regex spells and Python's does not: `\z` is
# `\Z`, a code point above `\xff` is `\uXXXX`, and `GAP` is the router's `VALUE_GAP_RANGES` (a run
# of whitespace and C0 and C1 control characters, as `_redaction._GAP_CHAR` reads it, issue #1035).
# The box runs each pattern from where the last match ended (`replace_with` over
# `(?P<pre>[\s\S]*?)(?:…)`), which is `finditer`. When the router's reading changes, these are
# copied again from its commit, and the commit and the checksum change with them.

BRK = r"\n\r\x00\x0b\x0c\x1c\x1d\x1e\x85  "
GAP = r"[\s\x00-\x1f\x7f-\x9f]"
PRINT_MARKER = r"\x27<a\x20redacted\x20value>\x27"
BOX_MARKER = r"\x27<a\x20value\x20the\x20box\x20redacted>\x27"
MARKERS = f"(?:{PRINT_MARKER}|{BOX_MARKER})"
KEPT = f'(?P<kept>(?-i:{MARKERS})(?:[\\x20\\t",}}{BRK}]|\\Z))'

_ENDS = r"\x20\t,})\];" + BRK
_RAW_END = rf"(?:[{_ENDS}]|\Z)"
_END = rf'(?:[{_ENDS}"]|\\|\Z)'
_QUOTE_DEPTHS = (1, 2, 3, 4)


def _escaped_quoted(quote: str, name: str, depth: int) -> str:
    run = 2**depth - 1
    # Never a bare `"`, the line's own, and never the quote itself after a shorter run.
    keep = rf'[^"\\{BRK}]' if quote == '"' else rf'[^{quote}"\\{BRK}]'
    return (
        rf"\\{{{run}}}{quote}(?:{keep}|\\+{keep}|\\{{{run + 1},}}{quote})*"
        rf"(?P<{name}{depth}>\\{{{run}}}{quote}{_END})"
    )


QUOTED_VALUE = (
    r'(?:"(?:[^"\\' + BRK + r"]|\\[^" + BRK + r'])*(?P<close_dq>"' + _RAW_END + ")"
    r"|\x27(?:[^\x27" + '"' + r"\\" + BRK + r"]|\\+[^\x27" + '"' + r"\\" + BRK + r"])*"
    r"(?P<close_sq>\x27"
    + _END
    + ")"
    + "".join("|" + _escaped_quoted('"', "close_edq", d) for d in _QUOTE_DEPTHS)
    + "".join("|" + _escaped_quoted(r"\x27", "close_esq", d) for d in _QUOTE_DEPTHS)
    + ")"
)
CLOSES = (
    "close_dq",
    "close_sq",
    *(f"close_edq{d}" for d in _QUOTE_DEPTHS),
    *(f"close_esq{d}" for d in _QUOTE_DEPTHS),
)


def x_name(blank: str) -> str:
    return rf"""(?i:x[-_]api[-_]?key)(?:\\*["\x27]{blank}*(?:=>|[:=,])|{blank}*(?::|=>))"""


X_API_KEY_QUOTED = f"{x_name(GAP)}{GAP}*b?{QUOTED_VALUE}"

# The header's own reading, as the servers read it (before the gap and with it), used only to hold
# the header's name, which reads its quote after any run of backslashes, to the servers'
# (`test_a_header_s_name_reads_its_quote_after_any_run_of_backslashes`).
BLANK = r"\s"


def x_label(blank: str) -> str:
    return rf"""{x_name(blank)}{blank}*(?:b?\\*["\x27])?"""


X_RUN = r"""[^\s"\x27&\\]"""
X_WORD = r"""(?:[^\s"\x27&\\`\x24]|\x24[^\s"\x27&\\({])[^\s"\x27&\\]*"""


def x_api_key(blank: str) -> str:
    label = x_label(blank)
    glued = rf"""{X_RUN}*?(?i:bearer){blank}+[A-Za-z0-9._~+/-]{{8,}}"""
    return (
        f"{label}(?:(?:(?i:bearer){blank}+)*{X_RUN}*?(?:(?i:bearer){blank}+{X_RUN}*?)?{label})*"
        rf"""(?:(?:(?i:bearer){blank}+)+(?:{glued}|{X_WORD})|{glued}|{X_RUN}+)"""
    )


X_API_KEY = x_api_key(BLANK)
X_API_KEY_GAP = x_api_key(GAP)
API_RUN = r"""(?:[^&\s"\\]|\\+[^&\s"\\])"""
API_LABEL = "api[-_]?key="
_EXPANSION = r"\x24\{(?:[^{}\"\\" + BRK + r"]|\\[^" + BRK + r"])*\}"
API_KEY_EXPANSION = (
    f'(?i)(?P<label>{API_LABEL}){GAP}*(?:{KEPT}|(?:\\\\*")?(?-i:{_EXPANSION}){API_RUN}*)'
)
API_KEY_QUOTED = f"(?i)(?P<label>{API_LABEL}){GAP}*(?:{KEPT}|{QUOTED_VALUE})"

_SERVER_RULES = tuple(re.compile(p) for p in (X_API_KEY_QUOTED, API_KEY_EXPANSION, API_KEY_QUOTED))
_SERVER_HEADER_RULES = tuple(re.compile(p) for p in (X_API_KEY, X_API_KEY_GAP))


def server_spans(text: str, values: set[int]) -> list[tuple[int, int]]:
    """What the servers' quoted and expanded readings take of `text`, as their block records it: a
    header from its start, an assignment from its label (or, where a credential's value starts at
    the label's end, from there), to the match's end less any close it captured; a kept marker no
    span."""
    spans = []
    for rule in _SERVER_RULES:
        for match in rule.finditer(text):
            groups = match.groupdict()
            if groups.get("kept") is not None:
                continue
            start = match.start()
            if "label" in groups and match.end("label") in values:
                start = match.end("label")
            close = next((groups[name] for name in CLOSES if groups.get(name) is not None), "")
            spans.append((start, match.end() - len(close)))
    return spans


def harness_redactions(text: str) -> tuple[set[int], list[tuple[int, int]]]:
    """Where `scrub` starts each credential's value in `text`, and every span it redacts."""
    values, spans = _redaction._spans(text)
    made = _redaction._redactions(text, values, spans)
    added = _redaction._added(text, values)
    return values, [(s, e) for s, e, _ in _redaction._with_spans(text, values, made, added)]


def uncovered(text: str) -> list[tuple[int, int]]:
    """Each span the servers take of `text` that no redaction `scrub` writes holds whole."""
    values, redactions = harness_redactions(text)
    return [
        (s, e)
        for s, e in server_spans(text, values)
        if e > s and not any(rs <= s and e <= re_ for rs, re_ in redactions)
    ]


# --- the issue's rows and the router's notes ---------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The issue's four rows.
        ('x-api-key: "K9abc K9def"', f'{REDACTED}"'),
        ("X-Api-Key: 'K9abc K9def' next", f"{REDACTED}' next"),
        ('apiKey="K9abc K9def" n=1', f'{REDACTED}" n=1'),
        ("api_key=${DEFAULT K9secretTail}", REDACTED),
        # A close stands at a JSON string's end and a call's.
        ('{"m":"api_key=\'K9a K9b\'"}', f'{{"m":"{REDACTED}\'"}}'),
        ("Client(api_key='K9a K9b')", f"Client({REDACTED}')"),
        ('{"m":"api_key=\\"K9a K9b\\""}', f'{{"m":"{REDACTED}\\""}}'),
        # An escaped quote closes only at its own depth: a deeper one is the value's.
        (
            '{"m":"x-api-key: \\"K9xC1 \\\\\\"x\\\\\\" K9xC2\\""}',
            f'{{"m":"{REDACTED}\\""}}',
        ),
        # Three levels deep, as JSON inside two JSON strings writes it.
        (
            '{"a":"{\\"b\\":\\"x-api-key: \\\\\\"K9d1 K9d2\\\\\\"\\"}"}',
            f'{{"a":"{{\\"b\\":\\"{REDACTED}\\\\\\"\\"}}"}}',
        ),
        # A bytes literal's quote, a gap before it, and every close the word's end allows.
        ("x-api-key: b'K9e1 K9e2'", f"{REDACTED}'"),
        ('x-api-key:\t"K9f1 K9f2";', f'{REDACTED}";'),
        ("x-api-key => 'K9g1 K9g2']", f"{REDACTED}']"),
        ('api_key="K9h1 K9h2"}', f'{REDACTED}"}}'),
        ("api_key='K9i1 K9i2',n=1", f"{REDACTED}',n=1"),
        # An expansion opened with a quote, and the rest of its word.
        ('api_key="${DEFAULT K9j1}tail" n=1', f'{REDACTED}" n=1'),
        ("api-key=${A K9k1}tail&next=1", f"{REDACTED}&next=1"),
        # A label that ends in a credential's name keeps it, its value one with the assignment's.
        ("X-API-KEY='K9l1 K9l2' n=1", f"X-API-KEY={REDACTED_VALUE} n=1"),
        # A header's name reads its quote after any run of backslashes, an even one included, as
        # the servers' does: its quoted value goes whole, and so does its unquoted one.
        ('{"x-api-key\\\\":"K9t1 K9t2"}', f'{{"{REDACTED}"}}'),
        ('x-api-key\\\\": K9u1 n=1', f"{REDACTED} n=1"),
    ],
)
def test_a_quoted_or_expanded_value_goes_whole(text: str, expected: str) -> None:
    assert scrub(text) == expected
    assert scrub(expected) == expected  # the marker reads back as itself
    assert uncovered(text) == []


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        # A quote that ends a logfmt value opens nothing (the header's own reading still takes
        # what follows it, as it did: more than the servers take, never less).
        ('msg="set x-api-key: " next=1', "msg="),
        # A quote that never closes at a word's end opens nothing: the rule's own reading decides.
        ("x-api-key: 'K9m1 K9m2'tail more", "more"),
        ('x-api-key: "K9n1 K9n2', "K9n2"),
        # A single quote never crosses the line's own `"`.
        ('{"m":"x-api-key: \'K9o1","n":"K9o2\'"}', "K9o2"),
        # An expansion that never closes is no expansion.
        ("api_key=${DEFAULT K9p1", "K9p1"),
    ],
)
def test_a_quote_that_does_not_close_at_a_word_s_end_opens_nothing(text: str, kept: str) -> None:
    """Where the servers' quoted reading takes nothing, neither does the harness's: the text after
    the value's first blank is the rule's own reading's to judge, as before."""
    assert server_spans(text, harness_redactions(text)[0]) == []
    assert kept in scrub(text)


@pytest.mark.parametrize("run", range(9))
@pytest.mark.parametrize("separator", [":", ": ", "=>", ",", "="])
@pytest.mark.parametrize("value", ["K9v1", '"K9v1 K9v2"', "'K9v1 K9v2'", "null, next"])
def test_a_header_s_name_reads_its_quote_after_any_run_of_backslashes(
    run: int, separator: str, value: str
) -> None:
    """A header's name reads its quote after any run of backslashes, an even one included, as the
    servers' name does, in the header's own reading and the quoted one alike: every span the
    servers' header readings take here, the harness redacts."""
    escape = "\\" * run
    text = f'{{"x-api-key{escape}"{separator}{value}}}'
    values, redactions = harness_redactions(text)
    taken = [m.span() for rule in _SERVER_HEADER_RULES for m in rule.finditer(text)]
    taken += server_spans(text, values)
    assert taken
    for s, e in taken:
        assert any(rs <= s and e <= re_ for rs, re_ in redactions), (text, (s, e))


def test_a_json_line_still_parses_with_its_quoted_keys_gone() -> None:
    record = {
        "h": "x-api-key: 'K9q1 K9q2'",
        "c": "Client(api_key='K9r1 K9r2')",
        "e": "api_key=${DEFAULT K9s1}",
    }
    for depth in range(1, 4):
        line: object = record
        for _ in range(depth):
            line = json.dumps(line)
        out = scrub(str(line))
        for key in ("K9q", "K9r", "K9s"):
            assert key not in out
        for _ in range(depth):
            out = json.loads(out)
        assert isinstance(out, dict)


# --- parity: the harness's reading ends no earlier than the servers' ----------------------------

#: The pieces the fuzz builds texts from: a label, a gap, an opener, a value's pieces, a close and
#: what follows it, each drawn so every reading is reached and most texts hold more than one.
_LABELS = [
    "x-api-key:",
    "X-Api-Key: ",
    "x_api_key =>",
    '"x-api-key": ',
    "'x-apikey',",
    '\\"x-api-key\\":',
    '"x-api-key\\\\": ',
    "api_key=",
    "apiKey=",
    "API-KEY=",
    "API_KEY=",
    "X-API-KEY=",
    "OPENAI_API_KEY=",
    "?api_key=",
]
_GAPS = ["", "", " ", "\t", "\x1b", " \x7f"]
_OPENERS = ['"', "'", "b'", '\\"', "\\'", '\\\\\\"', "\\\\\\'", "\\" * 7 + '"', "${", '"${', ""]
_PIECES = [
    "K9fuzz",
    " ",
    " ",
    "\t",
    "x",
    '\\"',
    '\\\\\\"',
    "\\" * 7 + '"',
    "'",
    '"',
    "\\",
    "\\\\",
    "${",
    "}",
    ",",
    ")",
    "&",
    "=",
    "\n",
    " ",
    "api_key=",
    "x-api-key: ",
]
_AFTER = ["", " ", ",", "}", ")", "]", ";", '"', "\\", "x", "\n", "'", " n=1", '"}', "&k=v"]


def _fuzz_text(rng: random.Random) -> str:
    parts = []
    for _ in range(rng.randint(1, 3)):
        parts += [rng.choice(["", "msg=", "{", "Client(", "a "]), rng.choice(_LABELS)]
        parts += [rng.choice(_GAPS), rng.choice(_OPENERS)]
        parts += [rng.choice(_PIECES) for _ in range(rng.randint(0, 6))]
        parts += [rng.choice(["", '"', "'", '\\"', "}", "\\" * 3 + '"']), rng.choice(_AFTER)]
    text = "".join(parts)
    for _ in range(rng.choice([0, 0, 1, 2])):
        text = json.dumps(text)[1:-1] if rng.random() < 0.5 else json.dumps({"m": text})
    return text


@pytest.mark.parametrize("seed", range(4))
def test_the_harness_takes_every_quoted_or_expanded_value_the_servers_take(seed: int) -> None:
    """On fuzzed texts of these shapes, every span the servers' quoted and expanded readings take is
    inside a redaction `scrub` writes. The fuzz bites: on 0.223.0 most texts holding a server span
    left some of it."""
    rng = random.Random(f"quoted-values:{seed}")
    reached = 0
    for _ in range(3000):
        text = _fuzz_text(rng)
        values, _ = harness_redactions(text)
        reached += any(e > s for s, e in server_spans(text, values))
        assert uncovered(text) == [], text
    assert reached > 500  # the fuzz reaches the readings it holds the harness to


def test_the_two_readings_are_the_servers_on_the_shared_pieces() -> None:
    """The quoted value is the servers' pattern, matched alike at every place of these texts."""
    assert _redaction._QUOTE_DEPTHS == _QUOTE_DEPTHS
    texts = [_fuzz_text(random.Random(f"shared:{n}")) for n in range(2000)]
    ours = re.compile(_redaction._QUOTED_VALUE)
    theirs = re.compile(QUOTED_VALUE)
    for text in texts:
        for at in range(len(text)):
            a, b = ours.match(text, at), theirs.match(text, at)
            assert (a and a.span()) == (b and b.span()), (text, at)


def test_the_readings_stay_linear() -> None:
    """No text makes a quoted or expanded reading re-read the text from every label: many labels
    whose quotes never close, at every depth, are read in about the time one long value is."""
    hostile = [
        'x-api-key: "' + "x-api-key: 'a " * 4000,
        "api_key=" + '\\"' + 'api_key=\\\\\\"a ' * 4000,
        "api_key=${" + "api_key=${a " * 4000,
        "x-api-key: " + "\\" * 7 + '"' + ("x-api-key: " + "\\" * 15 + '"a ') * 2000,
    ]
    for text in hostile:
        started = time.perf_counter()
        scrub(text)
        assert time.perf_counter() - started < 2.0, text[:40]


# --- the header value's opener reads its quote after any run of backslashes (issue #1057) -------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The issue's two rows: after an even run the servers take the value, and so does the harness.
        ('x-api-key: \\\\"K9abcdef', REDACTED),
        ("x-api-key: \\\\'K9abcdef n=1", f"{REDACTED} n=1"),
        # Four backslashes, a bytes literal's quote, and the separators after a quoted name.
        ('x-api-key => \\\\\\\\"K9abcdef', REDACTED),
        ("x-api-key: b\\\\'K9abcdef", REDACTED),
        ("'x-api-key', \\\\'K9abcdef", f"'{REDACTED}"),
    ],
)
def test_a_header_value_s_opener_reads_its_quote_after_an_even_run(
    text: str, expected: str
) -> None:
    assert scrub(text) == expected
    assert scrub(expected) == expected


@pytest.mark.parametrize("run", range(9))
@pytest.mark.parametrize("label", ["x-api-key:", "x-api-key: ", "X_API_KEY =>", '"x-api-key": '])
@pytest.mark.parametrize("quote", ['"', "'", "b'"])
def test_a_header_value_s_opener_reads_its_quote_after_any_run_of_backslashes(
    run: int, label: str, quote: str
) -> None:
    """Every span the servers' header readings take of a value opened by a quote after `run`
    backslashes, the harness redacts, and the key never ships."""
    escape = "\\" * run
    text = f"{label}{quote[:-1]}{escape}{quote[-1]}K9abcdef n=1"
    _, redactions = harness_redactions(text)
    taken = [m.span() for rule in _SERVER_HEADER_RULES for m in rule.finditer(text)]
    assert taken
    for s, e in taken:
        assert any(rs <= s and e <= re_ for rs, re_ in redactions), (text, (s, e))
    assert "K9abcdef" not in scrub(text)


def test_the_stated_cost_a_real_close_after_an_even_run_is_read_as_the_opener() -> None:
    """The capital's decision on issue #1057: after an even run the quote is the close of the string
    the header stands in. Where structure and the next string's quote follow it, it opens nothing
    (issue #939) and the record parses; before a number, a literal, an object or an array, the
    string loses its close, as one whose value ended in no backslash already did."""
    kept = '{"h":"x-api-key: \\\\","k":"v"}'
    assert scrub(kept) == kept
    assert json.loads(scrub(kept)) == {"h": "x-api-key: \\", "k": "v"}
    for line in ('["x-api-key: \\\\",1]', '["x-api-key: \\\\",null]', '["x-api-key: ",1]'):
        assert scrub(line) == f'["{REDACTED}'
        with pytest.raises(json.JSONDecodeError):
            json.loads(scrub(line))


#: A header's name, wherever it stands in a span the servers take (`_leftover_causes`).
_X_NAME = re.compile(x_name(GAP))
_GAP_CHAR = re.compile(GAP)
_STRUCTURE = frozenset(",:}]")


def _leftover_causes(text: str) -> list[str]:
    """Why each span the servers' header readings take of `text` is not inside a redaction `scrub`
    writes, read from the characters of it no redaction covers, a header's name taken out:

    - ``structure``: what is left is JSON's structure (``,``, ``:``, ``}``, ``]``) beside quotes,
      backslashes and gaps. The servers read a value of structure after a quote; the harness reads
      that quote as the close of the string the header stands in, which opens nothing (`_closes`,
      issue #939), because taking it would break the record and holds no key.
    - ``control``: what is left is control characters beside quotes, backslashes and blanks. The
      servers' reading before the gap (`BLANK`, which they keep beside the gap reading) takes a
      control character after the separator as a value; the harness reads it as a gap (issue
      #1035), and what follows it opened nothing.

    Anything else is ``unsorted``: a span the harness ends earlier than the servers do for a reason
    no one has named."""
    _, redactions = harness_redactions(text)
    covered = {i for s, e in redactions for i in range(s, e)}
    causes = []
    for rule in _SERVER_HEADER_RULES:
        for match in rule.finditer(text):
            s, e = match.span()
            if any(rs <= s and e <= re_ for rs, re_ in redactions):
                continue
            names = {i for m in _X_NAME.finditer(text, s, e) for i in range(m.start(), m.end())}
            left = [text[i] for i in range(s, e) if i not in covered and i not in names]
            core = {c for c in left if c not in "\\\"'" and not _GAP_CHAR.fullmatch(c)}
            if core and core <= _STRUCTURE:
                causes.append("structure")
            elif not core and any(_GAP_CHAR.fullmatch(c) and not c.isspace() for c in left):
                causes.append("control")
            else:
                causes.append("unsorted")
    return causes


def test_every_header_span_the_harness_leaves_to_the_servers_is_sorted_by_cause() -> None:
    """On the parity fuzz (12,000 texts), every span the servers' header readings take that no
    redaction `scrub` writes holds is left for a named cause, and none leaves a character of a key:
    only a header's name and JSON's structure, or a control character, beside quotes, backslashes and
    blanks (issue #1057). Before the opener read its quote after any run, 454 texts were left, many
    of them holding the key the fuzz plants."""
    counts: dict[str, int] = {}
    for seed in range(4):
        rng = random.Random(f"quoted-values:{seed}")
        for _ in range(3000):
            text = _fuzz_text(rng)
            for cause in set(_leftover_causes(text)):
                assert cause != "unsorted", text
                counts[cause] = counts.get(cause, 0) + 1
    # Both causes are reached, so the sort is held to something (266 and 41 texts when written).
    assert counts["structure"] > 100
    assert counts["control"] > 10


@pytest.mark.parametrize("gap", [0, 1, 7, 8, 12, 40])
@pytest.mark.parametrize("run", [0, 1, 2, 3, 4])
@pytest.mark.parametrize(
    "inner",
    [
        'x-api-key{gap}:{escape}"',
        'x-api-key:{gap}b{escape}"',
        "x-api-key{gap}=>{gap}{escape}'",
    ],
)
def test_a_label_holding_a_gap_inside_a_value_is_read_on(gap: int, run: int, inner: str) -> None:
    """A header's label may hold a gap of any length (issue #1035), and where one stands inside
    another header's value, the read-on (`_literal_spans`) reaches its name whatever the gap's
    length: a gap costs it no reach (issue #1057). Until then a gap of eight control characters put
    the name out of reach, and the key after it shipped while the servers took it."""
    escape = "\\" * run
    text = 'x-api-key: \\\\"' + inner.format(gap="\x01" * gap, escape=escape) + "K9abcdefgh n=1"
    assert "K9abcdefgh" not in scrub(text)
    _, redactions = harness_redactions(text)
    for rule in _SERVER_HEADER_RULES:
        for m in rule.finditer(text):
            assert any(rs <= m.start() and m.end() <= re_ for rs, re_ in redactions), (text, m)


def test_the_widened_opener_stays_linear() -> None:
    """A run of backslashes of any length is read once per label, quote or no quote after it."""
    hostile = [
        'x-api-key: \\\\"' * 20_000,
        "x-api-key: " + "\\" * 200_000 + '"',
        ("x-api-key: " + "\\" * 2_000) * 100,
        'x-api-key: \\\\",x-api-key: \\\\"]' * 10_000,
        '"x-api-key\\\\": \\\\"' * 10_000,
    ]
    for text in hostile:
        started = time.perf_counter()
        scrub(text)
        assert time.perf_counter() - started < 2.0, text[:40]


def test_an_opener_s_long_gap_is_read_once() -> None:
    """An opener's gap is stripped from its quote by one walk back (`_closes`), never by a pattern
    anchored at the end, which retried from every gap character: 400,000 characters of headers whose
    openers hold 4,000 control characters each took about three seconds on 0.222.0."""
    hostile = [
        ("x-api-key:" + "\x1b" * 4_000 + 'b\\"') * 100,
        ("api_key=" + "\x1b" * 4_000 + '\\"') * 100,
        ("x-api-key:" + "\x1b" * 2_000 + '"' + "\x1b" * 2_000 + "]") * 100,
    ]
    for text in hostile:
        started = time.perf_counter()
        scrub(text)
        assert time.perf_counter() - started < 1.0, text[:40]
