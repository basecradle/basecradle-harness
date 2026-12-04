"""The router's credential reading, carried verbatim for the parity test (issues #929, #934, #1058).

Below the imports is lines 116-799 of basecradle-router `src/basecradle_router/logfmt.py` at
`443aee6` (basecradle-router pull request 583, for basecradle-router#578 and #580; the file's blob
there is `c4ffefff4ebffe5f438924f7c7469ea058399399`, which a squash-merge keeps), byte for byte:
the whole file's sha256 there is `8e072cc58b4e97fce33d22e6946860b74d0b0010579f6e75f6b4a9a12ab83433`,
and the excerpt's is `4090886f9dbb3661e959093bffe781f869df9145a38a9b2dda0e760005316f8e`, which
`tests/test_credential_assignment.py` checks. It is never edited here: when the router's reading changes, the excerpt is copied again
from the router's commit, and the commit, the line range and both checksums change with it. The
test holds `_redaction.redact_credentials`, `_redaction._value_end` and `_redaction._shell_word_end`
to these functions.
"""

# ruff: noqa

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
import heapq
import re

# --- credential-named assignments (basecradle-router#491) -------------------------------------
#
# A line this repository renders never carries a credential-named assignment: the name stays,
# the value becomes REDACTED_VALUE, whatever the value looks like and whatever quoting surrounds
# it. "Names a credential" is the NOC's log-store canary's definition, its `credential_assignment`
# rule (basecradle-noc `observability/log-canary.json`), never a list of this repository's own:
#
#     [A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)(_BASE)?=[ ]*[^ ",}]{8,}
#
# (widened by @origin on 2026-11-17, basecradle-noc#1547: a bare word is a name, and `_BASE` is the
# one tail after the word, basecradle-router#504; and by the NOC on 2026-11-28, basecradle-noc#1849:
# a run of spaces may stand between the `=` and the value, basecradle-router#561).
#
# `tests/conftest.py` holds that pattern byte for byte, and the tests hold the pieces below to
# it: the words, the blanks it reads past, the value's stop characters and its floor must spell it
# exactly, and the canary's own pattern is the oracle every redacted line is checked against.

#: The words that make a name a credential's, in the canary's order.
CREDENTIAL_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSPHRASE")

#: The canary reads past a run of these after the ``=`` (#561): the redaction reads past every gap
#: (:data:`VALUE_GAP_RANGES`), which holds it.
CANARY_BLANKS = "[ ]*"

#: The canary reads a value as a run of anything but these, at least :data:`CANARY_VALUE_FLOOR`
#: characters long, from the character after the ``=`` and its blanks.
CANARY_VALUE_STOPS = ' ",}'
CANARY_VALUE_FLOOR = 8

#: The one tail the canary allows after a credential word, before the ``=`` (``SECRET_KEY_BASE=``).
#: No other: ``GH_TOKEN_FILE=``, ``API_KEY_ID=`` and ``MAX_TOKENS=`` name no credential.
CREDENTIAL_TAIL = "_BASE"

#: A credential name, up to the ``=`` it is assigned with. The canary's own name pattern,
#: ``[A-Z0-9_]*(…)(_BASE)?=``, run unanchored in a backtracking engine (Python's ``re``, jq's
#: Oniguruma) tries every start inside a long run of capitals and is quadratic in it: 50,000 of
#: them took jq 30 seconds, and a translator that stalls stops reading the pipe ``claude`` writes
#: into, which hangs the wake. This spelling matches before exactly the same ``=``s (pinned against
#: the canary's pattern by a test), and is linear: it starts only where a run of name characters
#: starts and extends lazily to a credential word and its tail. ``wake-runner``'s ``jq`` fallback
#: carries the same spelling.
CREDENTIAL_NAME = (
    r"(?<![A-Z0-9_])[A-Z0-9_]*?(?:" + "|".join(CREDENTIAL_WORDS) + f")(?:{CREDENTIAL_TAIL})?="
)
_CREDENTIAL_NAME = re.compile(CREDENTIAL_NAME)

#: What stands where a credential's value stood. It must read as one value to the redactor and as
#: no value to the canary: a single-quoted word, so redacting it again (bounded, then rendered)
#: leaves it as it is, with a space at its fourth character, so the canary's run after the ``=``
#: is ``'<a``, far under its floor, whatever follows, and still under it when a bound cuts the
#: marker and adds its ``…``. ``<redacted>`` alone is ten characters the canary reads as a value,
#: so ``GH_TOKEN=<redacted>`` would be the finding it replaced.
REDACTED_VALUE = "'<a redacted value>'"

#: What the first reading writes where the marker goes, until the gap reading writes it (#578): one
#: character, so the gap reading reads a marker the first wrote as one whole piece of a word and can
#: never open or close a quote on it, cut it, or read on from it. U+FDD0 is a noncharacter, which
#: Unicode reserves for a program's own use; the box writes the same one where its own marker goes
#: (``tests/credential_rule.py``, ``OWN``, #566). A text that already holds one is read with the
#: marker itself, as before #578, and the marker that goes over what it hid is still whole
#: (:func:`_back`).
OWN = "\ufdd0"

#: Every character journald, or Python reading a line, starts a new record or line at; a CRLF is
#: one. The translator cuts model-written text at these (``claude_stream.quoted``), and
#: ``wake-runner``'s ``jq`` fallback splits by this pattern, spelled for jq (pinned by a test).
_BREAK_CHARS = "\n\r\x00\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
RECORD_BREAKS = "\r\n|[" + _BREAK_CHARS + "]"

#: What may stand between a separator and the value it anchors (#561): a run of whitespace or
#: control characters, line breaks included (`A_TOKEN=<NEWLINE>value`, `A_TOKEN=  value`). Every
#: value rule reads past it, and the redacted span takes it with the value, so the marker stands
#: directly after the name (the NOC counts a marker only there). Unicode's whitespace and its
#: ``Cc`` category exactly, as ranges of code points (pinned by a test), so each engine spells one
#: set: :func:`value_gap_class` for Python's ``re``, ``tests/credential_rule.py`` for the box's
#: Rust regex. Over-redacting a word of prose after ``NAME= `` is the accepted cost; a credential
#: written in full is not.
VALUE_GAP_RANGES = (
    (0x00, 0x20),
    (0x7F, 0xA0),
    (0x1680, 0x1680),
    (0x2000, 0x200A),
    (0x2028, 0x2029),
    (0x202F, 0x202F),
    (0x205F, 0x205F),
    (0x3000, 0x3000),
)


def value_gap_class(spell: Callable[[int], str]) -> str:
    """The gap's character class, each code point written by ``spell``."""
    return (
        "["
        + "".join(spell(a) + ("-" + spell(b) if b > a else "") for a, b in VALUE_GAP_RANGES)
        + "]"
    )


#: The gap, as Python's ``re`` reads it.
_GAP_CLASS = value_gap_class(lambda point: re.escape(chr(point)))
_VALUE_GAP = re.compile(_GAP_CLASS + "*")
_GAP_CHAR = re.compile(_GAP_CLASS)
_GAP_ONLY = re.compile(_GAP_CLASS + "+")


#: The canary's value run, where it ends in every record the text can be written into: at one of
#: the canary's own stops, or at a record break, since no record holds a run across one.
_CANARY_RUN = re.compile("[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS) + "]*")

#: The same run in a text that holds :data:`OWN` where a marker goes (#578): one that reaches it
#: takes it and ends there, as the canary's run ends inside the marker, at its space; so a value the
#: run carries to it takes the marker whole, and the run never reads on from a marker.
_CANARY_RUN_TO_OWN = re.compile(
    "[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS + OWN) + "]*" + re.escape(OWN) + "?"
)

#: The characters that end an unquoted shell word: the shell's blanks and its newline.
_SHELL_BLANKS = " \t\n"


#: The end of a credential name, its ``=`` included: a credential word, the one tail, the ``=``. The
#: canary's name is unanchored, so whatever comes before the word, this is a name's end.
_NAME_END = re.compile("(?:" + "|".join(CREDENTIAL_WORDS) + f")(?:{CREDENTIAL_TAIL})?=\\Z")
_NAME_END_REACH = max(len(word) for word in CREDENTIAL_WORDS) + len(CREDENTIAL_TAIL) + 1


#: The runs of backslashes an escaped double quote is read after, ``2**d - 1`` at depth ``d``: what
#: a JSON writer leaves before a quote it escapes, once and up to three times over (#580). The
#: fleet's depths: the harness's ``_QUOTE_DEPTHS``, and the box's ``api[-_]?key=`` and ``x-api-key``
#: readings (#564).
_ESCAPED_QUOTE_RUNS = frozenset(2**depth - 1 for depth in (1, 2, 3, 4))

#: What may follow an escaped quote's close, so that it closes there: a word's end (a blank, a
#: ``,``, ``}``, ``)``, ``]`` or ``;``, a record break) or the close of the string it stands in (a
#: ``"`` or a backslash), as the fleet reads a close after any opener but a raw ``"`` (#564).
_ESCAPED_CLOSE_ENDS = frozenset(' \t,})];"\\' + _BREAK_CHARS)

#: What an escaped quote's piece never holds (#580): a record break, a bare ``"``, and what opens a
#: context in the shell word outside every quote (``'``, a backquote, ``(``, which ``$'`` and ``$(``
#: begin with; ``${`` is the other), so that reading never reads on past the piece's close.
_ESCAPED_SHUT = frozenset("\"'`(" + _BREAK_CHARS)


def _escaped_quote_end(text: str, at: int) -> int | None:
    """Where the piece an escaped double quote opens at ``at`` ends, past its close; or ``None``
    when nothing opens there (#580).

    A whole run of ``2**d - 1`` backslashes (no backslash before it) and a ``"`` opens a
    JSON-escaped piece at depth ``d``, and a quote after exactly that run closes it, where a word's
    end or the string's close follows. Inside it, a backslash run before anything but a quote is the
    piece's, and so is a quote escaped deeper than its own (an odd run longer than the opener's). It
    never crosses a bare ``"``, the line's own, a quote escaped less deeply, or a record break; nor
    anything the shell word would open there (:data:`_ESCAPED_SHUT`, ``${``, a quote after an even
    run): so the shell word, read as before #580, only ever ends inside the piece at a blank the
    piece crosses, and leaves its close where the piece does, and the value is never shorter than
    before. One that meets any of them before its close opens nothing, and the backslash is read as
    an escape, as before. A run's tail opens nothing (``\\\\\\"`` is no depth-1 quote after an
    escaped backslash), so every place a piece of a depth opens stops every reading of that depth:
    each place is crossed by at most one failed reading per depth, and the reading is linear, in a
    backtracking engine too."""
    if at and text[at - 1] == "\\":
        return None
    n = len(text)
    j = at
    while j < n and text[j] == "\\":
        j += 1
    run = j - at
    if run not in _ESCAPED_QUOTE_RUNS or j >= n or text[j] != '"':
        return None
    j += 1
    while j < n:
        c = text[j]
        if c in _ESCAPED_SHUT or text.startswith("${", j):
            return None
        if c != "\\":
            j += 1
            continue
        k = j
        while k < n and text[k] == "\\":
            k += 1
        if k < n and text[k] == '"':
            if k - j > run and (k - j) % 2:
                j = k + 1  # a quote escaped deeper than its own: the piece's
                continue
            if k - j == run and (k + 1 == n or text[k + 1] in _ESCAPED_CLOSE_ENDS):
                return k + 1
            return None
        j = k  # a run before no quote: the piece's
    return None


def _shell_word_end(text: str, start: int, *, pieces: bool = True) -> tuple[int, bool]:
    """Where the shell word from ``start`` ends: at a blank outside every quote, or the end.

    One word as the shell reads it, so a value is taken whole whatever surrounds it: a single- or
    double-quoted string, an ANSI-C ``$'…'``, a ``$(…)``, ``${…}`` or ``(…)`` (each nesting as the
    shell's does, quotes inside included), a backquoted command, and a backslash escape (but of a
    tab outside every quote: the backslash is then the word's last character, since the canary's
    run crosses the tab and a scheme word after it is the value's, #502's review). Only a
    space, a tab or a newline ends an unquoted word, as in the shell, so no other character can cut
    a value short. Outside every quote, a JSON-escaped double quote (``\\"``, at any of the fleet's
    depths) opens a piece that goes to its close (:func:`_escaped_quote_end`, #580), so a value a
    JSON writer escaped (``API_KEY=\\"a b\\"``) goes whole; the word goes on after the close, as a
    shell word, so a ``"`` there (the close of the string the piece stands in) opens a quote, as
    before, and the record after it goes with the value: never shorter than before. A piece that
    never closes, or that holds what the word would open, opens nothing; and with ``pieces``
    false, none opens at all, as before #580 (:func:`_hidden` reads every value both ways). A
    quote or a substitution still open at a record break ends there: it is prose (an apostrophe, a
    markdown backquote) far more often than a value that spans lines, and read on it would hide the
    rest of a reply. Iterative, with its own stack, so no depth of nesting can exhaust the
    interpreter's.

    The word also ends just past a credential name's ``=`` that stands outside every quote and
    substitution in it (``x,DB_PASSWORD=…``), and then says so: the rest of the word is that name's
    value (#504's review, from basecradle-harness#928). A name inside a quote is the quote's text.
    Returns where the word ends, and whether it ends at a name's ``=``.
    """
    stack: list[str] = []  # what closes each open context: ' " ` ) } and $' for ANSI-C
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        top = stack[-1] if stack else ""
        if top and c in _BREAK_CHARS:
            return i, False
        if top == "'":
            if c == "'":
                stack.pop()
            i += 1
        elif top == "$'":
            if c == "\\":
                i += 2
                continue
            if c == "'":
                stack.pop()
            i += 1
        elif c == "\\":
            if pieces and not top and (escaped := _escaped_quote_end(text, i)) is not None:
                i = escaped
                continue
            if not top and text.startswith("\t", i + 1):
                # A backslash before a tab is the word's last character (#502's review).
                return i + 1, False
            i += 2
        elif top == "`":
            if c == "`":
                stack.pop()
            i += 1
        elif top == '"':
            if c == '"':
                stack.pop()
                i += 1
            elif text.startswith(("$(", "${"), i):
                stack.append(")" if text[i + 1] == "(" else "}")
                i += 2
            else:
                if c == "`":
                    stack.append("`")
                i += 1
        else:  # outside every quote: the word itself, or inside a ( ), $( ) or ${ }
            if not top and c in _SHELL_BLANKS:
                break
            if (
                not top
                and c == "="
                and _NAME_END.search(text, max(start, i + 1 - _NAME_END_REACH), i + 1)
            ):
                return i + 1, True
            if top and c == top:
                stack.pop()
                i += 1
            elif text.startswith("$'", i):
                stack.append("$'")
                i += 2
            elif text.startswith(("$(", "${"), i):
                stack.append(")" if text[i + 1] == "(" else "}")
                i += 2
            else:
                if c in "'\"`":
                    stack.append(c)
                elif c == "(" and top != "}":
                    stack.append(")")  # an array, a subshell, arithmetic
                i += 1
    return min(i, n), False


#: A bearer header's scheme word, which is never a credential's whole value: the token after it is
#: (#497). The fleet's one definition is basecradle-harness ``docs/telemetry.md`` → Credential
#: Scrubbing (basecradle-harness#929): ``bearer`` in any case, glued to anything before it, followed
#: by whitespace. So a word is a scheme word when it ends in these six letters as written, whatever
#: comes before them: ``Bearer``, ``abc-bearer``, ``x"q"bearer``, ``(a)Bearer`` (#510). The box's
#: rule (``tests/credential_rule.py``, ``SCHEME``) and ``wake-runner``'s ``jq`` fallback build their
#: scheme word's end from this one spelling (pinned by a test).
_SCHEME_LETTERS = "bearer"
SCHEME_WORD = f"(?i:{_SCHEME_LETTERS})"
_SCHEME_WORD = re.compile(SCHEME_WORD)
_SCHEME_WORD_LENGTH = len(_SCHEME_LETTERS)

#: What stands between a scheme word and its token: blanks, never a newline, in the first reading;
#: the gap (:data:`VALUE_GAP_RANGES`, #561) in the gap reading, as the box reads it.
_SCHEME_BLANKS = re.compile("[ \t]+")
_SCHEME_GAP = re.compile(_GAP_CLASS + "+")

#: The characters, beyond a blank, a canary stop and a record break, that a word may not hold
#: unquoted before the tab ahead of a bearer scheme word (#502): a quote's opener, a backslash's
#: escape and a parenthesis, whose reading a regular expression cannot nest. Each of the three
#: copies builds its lead word from this one spelling: the print site's :data:`_LEAD_WORD`, the
#: box's rule (``tests/credential_rule.py``, ``LEAD_WORD``) and ``wake-runner``'s ``jq`` fallback
#: (pinned by a test).
LEAD_OPENERS = "'`\\("


def _run_char(but: str = "") -> str:
    """A character of the canary's run (a tab is one), and none of ``but``."""
    return "[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS + but) + "]"


#: A word the canary's run crosses whole, and the tabs after it: what stands before a scheme word
#: that a tab glues to a value (``x<TAB>Bearer``, ``'q'<TAB>KBearer``), so the token after that
#: scheme word goes with the value. Its pieces each close inside the run: a bare character, a
#: backslash and the character after it, a single-quoted piece and a backquoted one (in which a
#: backslash escapes), so each piece has one reading and the word one end in every engine, the
#: shell word's. A backslash before the tab is the word's last character, as the shell reading has
#: it here (``a\<TAB>Bearer``: the canary's run crosses the tab). A word holding a quote that never
#: closes there, a ``"``, a ``(``, a blank or a stop is no lead word, and no scheme word after it is
#: read as one: that is the definition, in all three copies alike.
_LEAD_PIECE = (
    "(?:"
    + "|".join(
        [
            _run_char("\t" + LEAD_OPENERS),  # a bare character: neither a tab nor an opener
            "\\\\" + _run_char("\t"),  # an escape, of a quote or a backslash included
            "'" + _run_char("'") + "*'",  # single-quoted: no escape inside
            "`(?:" + _run_char("`\\") + "|\\\\" + _run_char() + ")*`",  # backquoted
            "\\(" + _run_char("()'`\\") + "*\\)",  # a parenthesis, closed, one level, no quote
        ]
    )
    + ")"
)
_LEAD_WORD = re.compile(f"(?:{_LEAD_PIECE}+\\\\?|\\\\)\t+")

#: The tabs a value may open with: the canary's run crosses them to its first word.
_TABS = re.compile("\t*")


#: Where a marker at a value's head ends it: a blank, a canary stop or a record break after it (the
#: canary's own run ends inside the marker, at its space), as the box's rule keeps one
#: (``tests/credential_rule.py``, ``MARKER_END``), so a value redacted where it is bounded and again
#: where it is rendered stays one marker.
_MARKER_ENDS = frozenset("\t" + CANARY_VALUE_STOPS + _BREAK_CHARS)

#: What a word after a tab may not start with, to be reached across it: a blank, a ``,`` or a ``}``
#: (the canary's stops, which end its run and are structure on a JSON line) and a record break, so
#: no word the value reaches this way starts in the next record. A ``"`` may: it opens the word's
#: quoted piece, as the box's parity reading takes it.
_UNREACHED = frozenset(CANARY_VALUE_STOPS.replace('"', "") + _BREAK_CHARS)


def _reached(text: str, at: int) -> bool:
    return at < len(text) and text[at] not in _UNREACHED


def _token_after_a_scheme_word(text: str, floor: int, end: int, gap: bool = False) -> int | None:
    """Where the token starts, when what was read from ``floor`` ends at ``end`` in a bearer scheme
    word (:data:`_SCHEME_WORD`), with a word on its record after its blanks; else ``None``. A value
    never ends between a scheme word and its token, whatever the scheme word is glued to: a word
    the shell reads (``x"q"bearer``), or one a tab glues to the value (``(a)<TAB>Bearer``, the
    canary's run taking the scheme word, the review of #502). In the gap reading (``gap``, #561) the
    scheme word stands before any gap characters its word ends in (a carriage return or a NUL is no
    shell blank, so ``Bearer<CR>`` is one word): they are its gap's, and so is every blank or break
    after them."""
    stem = end
    while gap and stem > floor and _GAP_CHAR.fullmatch(text, stem - 1, stem):
        stem -= 1
    if stem - floor < _SCHEME_WORD_LENGTH or not _SCHEME_WORD.fullmatch(
        text, stem - _SCHEME_WORD_LENGTH, stem
    ):
        return None
    blanks = (_SCHEME_GAP if gap else _SCHEME_BLANKS).match(text, stem)
    if blanks is None or not _reached(text, blanks.end()):
        return None
    return blanks.end()


def _kept_end(text: str, at: int, own: str) -> int | None:
    """Where a marker at ``at`` ends, when the canary's run would end after it: the marker, or the
    character the first reading wrote in its place (``own``, :data:`OWN`); else ``None``."""
    for marker in (REDACTED_VALUE, own):
        if text.startswith(marker, at):
            after = at + len(marker)
            if after == len(text) or text[after] in _MARKER_ENDS:
                return after
    return None


def _value_end(
    text: str,
    start: int,
    gap: bool = False,
    past: int | None = None,
    own: str = REDACTED_VALUE,
    *,
    pieces: bool = True,
) -> int:
    """Where a credential's value from ``start`` ends: past every word the value reaches, each read
    whole as a shell word, and past the canary's run.

    In the gap reading (``gap``, #561) the value reaches its first word past the gap it opens with
    (:data:`VALUE_GAP_RANGES`), after the name's ``=`` and after an inner name's alike, so a line
    break or a blank between a name's ``=`` and its value never leaves the value; and a scheme word
    reaches its token across a gap (:func:`_token_after_a_scheme_word`). A value that is nothing but
    a gap to the text's end is the canary's run alone. With ``past``, the walk stops as soon as the
    value reaches past it: all :func:`_reaches_farther` asks. With ``pieces`` false, every word is
    read with no JSON-escaped piece (:func:`_shell_word_end`).

    A value reaches its first word, after any tabs it opens with, unless it opens with a marker
    where the canary's run would end after it, which is the whole value: :data:`REDACTED_VALUE`,
    or ``own``, the character the first reading writes in its place (:data:`OWN`, #578). From a
    word it reaches:

    1. **Across a tab** to the next word, while the word is a lead word (:data:`_LEAD_WORD`): the
       canary's run crosses a tab, so a word after one is still the value's (#502). The next word
       must start where a run could go on (:func:`_reached`).
    2. **Across blanks** to the next word, while the word ends in a bearer scheme word
       (:data:`_SCHEME_WORD`, glued to anything before it, #510), so a doubled scheme word goes with
       the token after both (#497), and wherever the value would end just after one, a scheme word
       a tab glues to it included (:func:`_token_after_a_scheme_word`). A scheme word with nothing
       after it on its record is the value alone.
    3. **Into a value of its own** at a credential name's ``=`` outside every quote in the word
       (``x,DB_PASSWORD=<TAB>…``): the redactor's next search starts past that ``=``, so the name's
       value is read here, by this same reading, and goes with this one (#504's review).

    Each word is read once, the canary's run once from each place the value goes on past it, and the
    walk stops where a word's shell reading runs past its lead word's tab (a ``${`` the lead word
    reads as plain text): the value already reaches that far. So the value is linear in its
    length."""
    canary_run = _CANARY_RUN if own == REDACTED_VALUE else _CANARY_RUN_TO_OWN
    run_end = canary_run.match(text, start).end()
    end = run_end
    at = start
    while True:  # a value from `at`
        if past is not None and end > past:
            return end
        if gap:
            at = _VALUE_GAP.match(text, at).end()  # the gap before it is the value's (#561)
            if not _reached(text, at):
                # Nothing but a gap, or a gap before a `,`, a `}` or the text's end, as after a
                # scheme word's gap: the canary's run is the whole value.
                return end
            if at >= run_end:  # the canary's run from where the value starts, past its gap
                run_end = canary_run.match(text, at).end()
                end = max(end, run_end)
        floor = at
        if (kept := _kept_end(text, at, own)) is not None:
            return max(end, kept)
        if not gap and (tabs := _TABS.match(text, at).end()) > at:
            if not _reached(text, tabs):
                return end  # nothing after the tabs is the value's: a blank, a stop or a break
            at = tabs
        while True:  # the words it reaches
            if past is not None and end > past:
                return end
            word_end, at_a_name = _shell_word_end(text, at, pieces=pieces)
            end = max(end, word_end)
            if at_a_name:
                break  # a credential name's `=`: its value is read as one from here
            if (token := _token_after_a_scheme_word(text, at, word_end, gap)) is not None:
                at = token  # a word after the blanks, on the same record
                if at >= run_end:
                    run_end = canary_run.match(text, at).end()
                    end = max(end, run_end)
                continue
            lead = _LEAD_WORD.match(text, at)
            if lead is None or word_end > lead.end() or not _reached(text, lead.end()):
                # No lead word, one the shell reads past, or nothing after its tabs: the value ends,
                # unless it ends just after a scheme word.
                if (token := _token_after_a_scheme_word(text, floor, end, gap)) is None:
                    return end
                at = floor = token
                if at >= run_end:
                    run_end = canary_run.match(text, at).end()
                    end = max(end, run_end)
                continue
            at = lead.end()
        at = word_end
        if at >= run_end:
            run_end = canary_run.match(text, at).end()
            end = max(end, run_end)


def redact_credentials(text: str) -> str:
    """``text`` with every credential-named assignment's value replaced by :data:`REDACTED_VALUE`.

    The name stays. The value (:func:`_value_end`) is every shell word it reaches from the
    character after the ``=`` (:func:`_shell_word_end`), so a quoted value, a ``"$(…)"`` or a value
    a JSON writer escaped (``\\"a b\\"``, #580) goes whole, and the canary's own run, so whatever
    the canary would read as the value is gone in every record the text is written into, a prose
    line that keeps a tab included. It reaches across a tab after a lead word (#502), past a
    bearer scheme word to its token (#497: any word ending in one, #510), and into the value of a
    credential name standing in it outside a quote (#504's review).
    A gap of whitespace or control characters before a value, line breaks included, is the value's
    and is taken with it, so the marker stands directly after the name (#561): read by a second
    reading after the first, on what the first left. A word of prose after ``NAME= `` is the
    accepted cost. An empty value (nothing but spaces and record breaks before the text's end, a
    ``,`` or a ``}``) has nothing to hide and is left as it is; a run the canary would read there
    (a tab, an escape) is still redacted.
    Linear in ``text``, and idempotent: a marker where the canary's run would end after it is a
    whole value, so a value redacted where it is bounded and again where it is rendered stays one
    marker. Every marker is written whole (#578): the first reading writes one character in its
    place (:data:`OWN`), which the gap reading reads as one piece, never cut. Both readings are
    made once with a JSON-escaped piece and once without one, and every character either pass
    hides is hidden (:func:`_hidden`).
    """
    if "=" not in text:
        return text
    return _read_twice(text)


def _read_twice(text: str) -> str:
    """``text`` read by the first reading, then by the gap reading on what it left, each marker the
    first wrote whole.

    Two readings, the gap reading after the first and on what it left (#561), never in its place:
    read in place, a value past a gap held a later name its reading took as text (inside a quote),
    and that name's own value shipped. The gap reading only writes a marker over what the first
    left, so the redaction never takes less than the first reading did alone, but for a value of
    gap characters alone the first leaves to it and it reads as empty (``B_KEY=<NUL><TAB>}``),
    which holds nothing to hide. The first leaves to it every value of gap characters alone, and
    every value the gap reading reaches farther from the same ``=`` (a marker there would be one the
    gap reading keeps), going on past that value as it always did. ``wake-runner``'s ``jq`` fallback
    reads farther by the same window (``tests/fallback_rule.py``, basecradle-router#578).

    The first reading writes :data:`OWN` where its marker goes (#578). The gap reading visits every
    name the first reading marked and keeps its :data:`OWN` as it keeps a marker, writing the marker
    over it where it stands; one a quote or a value runs over goes whole with that span. So no
    :data:`OWN` is left once both readings are done. Written as the marker itself, it was text the
    gap reading read again: a quote that reading opened before a name (``A_TOKEN= 'q B_TOKEN=…``)
    closed on the marker's opening ``'``, its value ended inside the marker, and the marker's tail
    shipped behind the gap reading's own. A text that already holds :data:`OWN` is read with the
    marker itself, as before #578.

    Both readings make one pass (:func:`_hidden`), and two passes are made on every text: this
    one, and ``main``'s before #578, without a JSON-escaped piece and with the marker written where
    it stands. The marker goes over every character either pass hides, written from the spans each
    reading marks, so it is written once over what both hid, and whole, and the redaction never
    keeps a character ``main`` took (#578): a piece only lengthens a value, but the word a value
    it lengthened reads on with can open a quote over a later name (``A_TOKEN=\\"a b\\",'B_TOKEN='
    K9…``), and the marker written whole closes no quote the gap reading opened before a name
    (``A_TOKEN=<TAB> 'q B_TOKEN=x C_TOKEN=<LF>K9…``, where the cut marker's ``'`` closed it and
    ``C_TOKEN=`` was read): in each, that name is text and never searched in this pass, and its
    value is hidden by ``main``'s.
    """
    own = REDACTED_VALUE if OWN in text else OWN
    spans = heapq.merge(
        _hidden(text, own, pieces=True), _hidden(text, REDACTED_VALUE, pieces=False)
    )
    return _written(text, list(_union(spans)), REDACTED_VALUE)


def _hidden(text: str, own: str, *, pieces: bool) -> list[tuple[int, int]]:
    """Where both readings, the first and then the gap reading on what it left, hide ``text``: the
    spans the first marks, and the gap reading's spans read back into ``text`` (:func:`_back`), in
    order, every two that overlap or touch made one.

    :func:`_read_twice` makes the two readings twice, with a JSON-escaped piece
    (:func:`_escaped_quote_end`) and ``own``, and as ``main`` made them, without one (``pieces``)
    and with the marker itself, and hides every character either pass hides (#578, from
    basecradle-harness#1058). Each pass is whole, both of its readings made one way: united reading
    by reading instead, a value the first reading leaves to the gap reading in one pass
    (:func:`_reaches_farther`) is marked short by the other, and the gap reading keeps that mark,
    so the redaction took less than either pass alone."""
    first = list(_marked(text, gap=False, own=own, pieces=pieces))
    middle = _written(text, first, own)
    gap = _marked(middle, gap=True, own=own, pieces=pieces)
    return list(_union(heapq.merge(first, _back(gap, first, len(own)))))


def _back(
    spans: Iterable[tuple[int, int]], first: list[tuple[int, int]], own: int
) -> Iterator[tuple[int, int]]:
    """``spans``, read in the text the first reading wrote (``own`` characters over each of the
    ``first`` spans), each read back into the text it read, in order. A span that starts or ends
    inside a mark the first wrote takes that mark's whole span: so a gap reading that cuts a marker
    the text already held (a text holding :data:`OWN` is read with the marker itself) hides the
    whole value it stood for."""
    i = 0
    shift = 0  # how much farther a place in the text stands than in what the first wrote
    starts: list[int] = []  # where each of the first's marks stands in what it wrote
    for start, end in first:
        starts.append(start - shift)
        shift += end - start - own

    def read_back(at: int, *, ends: bool) -> int:
        nonlocal i
        while i < len(first) and starts[i] + own <= at:
            i += 1
        if i < len(first) and (starts[i] < at if ends else starts[i] <= at):
            return first[i][1] if ends else first[i][0]
        if i == 0:
            return at
        return at + first[i - 1][1] - (starts[i - 1] + own)

    for start, end in spans:
        yield read_back(start, ends=False), read_back(end, ends=True)


def _written(text: str, spans: Iterable[tuple[int, int]], marker: str) -> str:
    """``text`` with ``marker`` over each of ``spans``, which are in order and apart."""
    out: list[str] = []
    pos = 0
    for start, end in spans:
        out.append(text[pos:start])
        out.append(marker)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _redacted(text: str, *, gap: bool, own: str = REDACTED_VALUE) -> str:
    """``text`` with each value one reading marks (:func:`_marked`, with a JSON-escaped piece) made
    a marker where it stands: the gap reading's :data:`REDACTED_VALUE`, the first reading's
    ``own``. Each reading wrote its markers in place so before #578, and the tests read the marker
    that cut by it; the reading is otherwise today's (the piece, the farther reading), so a test
    measures the place a marker is written, never the reading before #580 or #578's window."""
    return _written(
        text, _marked(text, gap=gap, own=own, pieces=True), REDACTED_VALUE if gap else own
    )


def _marked(text: str, *, gap: bool, own: str, pieces: bool) -> Iterator[tuple[int, int]]:
    """Where one reading marks each value, in order: the span from the character after a credential
    name's ``=`` to the value's end (:func:`_value_end`), the next name searched for past it. The
    first reading (not ``gap``) leaves a value of gap characters alone to the gap reading, and every
    value that reading reaches farther (:func:`_read_twice`), and an empty value marks nothing."""
    pos = 0
    while (match := _CREDENTIAL_NAME.search(text, pos)) is not None:
        start = match.end()
        end = _value_end(text, start, gap, own=own, pieces=pieces)
        if end > start and (
            gap
            or not (
                _GAP_ONLY.fullmatch(text, start, end)
                or _reaches_farther(text, start, end, pieces=pieces)
            )
        ):
            yield start, end
        pos = end


def _union(spans: Iterable[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    """``spans``, in order of their starts, with every two that overlap or touch made one."""
    current: tuple[int, int] | None = None
    for start, end in spans:
        if current is not None and start <= current[1]:
            current = (current[0], max(current[1], end))
            continue
        if current is not None:
            yield current
        current = (start, end)
    if current is not None:
        yield current


#: How far past a value the gap reading is read to say whether it reaches farther (#561): a reading
#: that reaches the window's end is farther. Bounded, so the first reading stays linear however
#: far a quote left open would carry the gap reading; the box reads its own by the same window
#: (``tests/credential_rule.py`` ``FARTHER_WINDOW``).
FARTHER_WINDOW = 4096


def _reaches_farther(text: str, start: int, end: int, *, pieces: bool = True) -> bool:
    """Whether the gap reading of the value from ``start`` reaches past ``end``, the first reading's
    end, read within :data:`FARTHER_WINDOW` characters past it and no farther than it must, with a
    JSON-escaped piece or without one as the first reading was (``pieces``). Only a first reading
    that ends at a gap character can be read farther: the gap reading reads past a gap only at a
    value's start, after an inner name's ``=`` and after a scheme word, and the first reading ends
    at each of those right before the gap."""
    if end >= len(text) or not _GAP_CHAR.match(text, end):
        return False
    # The window starts past the gap at the first reading's end, however long it runs, so a gap
    # longer than the window never hides the value after it.
    gap_end = _VALUE_GAP.match(text, end).end()
    window = text[start : gap_end + FARTHER_WINDOW]
    return _value_end(window, 0, gap=True, past=end - start, pieces=pieces) > end - start
