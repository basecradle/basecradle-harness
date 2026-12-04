"""What a secret is, in one place, and the one redaction every text the harness writes goes through.

Issue #999 (`@origin`, 2026-11-23): *"a single place that says what should be redacted, and then
apply that as needed to many systems."* Until it, the credential scrub lived inside the log module
and only log lines went through it; what the harness filed into memory, and the text a browser tool
saved under the agent's home, did not. So the definition moved here, and every place the harness
writes text down asks this module:

- **log lines** (`_observability.kv`, `_observability.ScrubbingFormatter`): the scrub they always
  had, unchanged in what its shapes catch, now with the value half beside it;
- **what is filed into memory**, before it is filed (`_wake.WakeAgent._observe`, the one place the
  harness mines, and `_memory.SqliteMemoryStore.write`, the one place a fact the model writes is
  stored);
- **the text files a tool saved in its capture folder** (`_mcp.McpTool.run`, after the call that
  wrote them; `redact_file`).

**A text held in pieces is redacted as one** (`scrub_parts`, issue #1020): a reply cut off at its
output budget and the resume that finished it are one reply in two messages, so the transcript,
the resume's journal line and the exchange memory is handed redact them together.

**Two halves, and both run everywhere** (`scrub`):

- **By value** (`configured_values`): the agent's own configured secrets, which the harness knows at
  run time — every environment variable whose whole name names a credential by the assignment
  rule's own words (``BASECRADLE_TOKEN``, ``AI_API_KEY``, ``NTFY_DM_TOKEN``), and every credential it
  holds as a `Secret` (an MCP server's credential-named ``env`` entry, a key a library caller passed
  in). This half needs no pattern and catches a vendor nobody has listed.
- **By shape**: the vendor key prefixes, the credential-named assignment, the bearer header, a key
  in a query, an ``api_key=``, an ``x-api-key`` header, a credential-named JSON member and a
  heartbeat URL.

**What a secret looks like is data, and public data** (``data/secret-shapes.json``, documented in
``docs/secret-shapes.md``, the way the price tables are: issue #997). The prefixes and their runs,
the assignment rule's words, tail, stops and floor, the bearer scheme and its token, each family of
label names, the heartbeat path and both markers are read from that file and nowhere else, so the
fleet's own scans and log pipeline read the same definition and no reader imports a harness module.
What stays code is the *reading*: how a value is found once a label is (a shell word, an escaped
quote at any depth, a JSON string's close), and the union every rule's spans are merged into. Those
are this package's, and each reader of the file does its own.

**What neither half can catch, stated plainly**: an unlisted vendor's key that is not one of the
agent's configured secrets. A key the agent was handed in a message, read off a page, or holds in a
file the harness never loaded is not a value it knows, and if it has no listed shape, nothing here
redacts it. That is why the agent is told a secret put anywhere else *may* be redacted, never that
it will be (`_defaults/prompts/initialize.md`).

**Never the places that are meant to hold a secret.** Nothing here walks a directory: each caller
hands it one text, or one file it names, and the capture folder's caller (`_mcp`) names exactly
which files that is. The agent's configuration, its credential files, the vault and the wallets are
not in it, and are never read for redaction or changed.

A file this package cannot read is a broken install, so it fails at import like a missing module
would (`ShapesFileError`), as the prices file does.
"""

from __future__ import annotations

import heapq
import json
import os
import re
import stat
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from basecradle_harness._secret import known_secrets

#: Where the file sits inside the package (``basecradle_harness/data/secret-shapes.json``).
RESOURCE = ("data", "secret-shapes.json")

#: What the file says it is. A reader checks both before trusting a field.
FORMAT = "basecradle-harness-secret-shapes"
FORMAT_VERSION = 1


class ShapesFileError(RuntimeError):
    """The package's secret-shapes file is missing, unparseable, or not a format this version reads."""


@cache
def load() -> Mapping[str, Any]:
    """The whole secret-shapes file, parsed and checked for its format and version."""
    where = "/".join(RESOURCE)
    try:
        node = resources.files("basecradle_harness")
        for part in RESOURCE:  # one segment per call: not every 3.11 Traversable takes several
            node = node.joinpath(part)
        data = json.loads(node.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ShapesFileError(f"the package's {where} cannot be read: {exc}") from exc
    if not isinstance(data, dict):
        raise ShapesFileError(f"the package's {where} is not a JSON object")
    found = (data.get("format"), data.get("format_version"))
    if found != (FORMAT, FORMAT_VERSION):
        raise ShapesFileError(
            f"the package's {where} is {found!r}, not {(FORMAT, FORMAT_VERSION)!r}"
        )
    return data


def _section(name: str) -> Mapping[str, Any]:
    try:
        return load()[name]
    except (KeyError, TypeError) as exc:
        raise ShapesFileError(f"the secret-shapes file carries no {name!r} section") from exc


def _names(section: str) -> str:
    """A family of label names as one regular-expression alternation, longest first, each literal."""
    names = sorted(_section(section)["names"], key=lambda name: (-len(name), name))
    return "|".join(re.escape(name) for name in names)


def _longest(section: str) -> int:
    return max(len(name) for name in _section(section)["names"])


_MARKERS = _section("markers")

#: What stands where a secret stood, but for a credential-named assignment's value.
REDACTED = _MARKERS["redacted"]

#: Credential shapes scrubbed out of any logged value — defense in depth at the *source*, so a
#: secret never enters the journal in the first place rather than relying on the shipping layer to
#: catch it later. An error text is the realistic carrier: an exception from a drop-in tool or MCP
#: server can embed the request URL (``…?api_key=…``) or an ``Authorization`` header, and a
#: provider's own 4xx body can echo the key it rejected.
#:
#: **This is the first line, and it carries every shape the box's second line does** (issue #787;
#: `docs/telemetry.md` → Credential Scrubbing). The fleet's Vector ``ai_scrub`` transform redacts the
#: journal again before it ships, but this package also runs where no Vector exists — a developer's
#: laptop, anyone's fork — so the harness never leaves a shape it knows of to a layer that may not be
#: there. The two lists cannot be one list (one is VRL in another repository), so the rule is that
#: this one is a **superset**: a shape added to ``ai_scrub`` is added here, at no longer a minimum,
#: and `tests/test_log_value_cut.py` holds one fabricated sample per box rule, each at the box's own
#: minimum. The one stated difference is the bearer rule, which needs eight characters here so a
#: diagnosis like "Bearer token missing" keeps its words; no real bearer credential is shorter.
#: Every rule is linear in the input (a value is scrubbed before it is cut, so it can be long); the
#: heartbeat rule is the one that needs care to stay so (`_HEARTBEAT_RUN`). Covered: the fleet's
#: own key shapes (OpenAI/Anthropic ``sk-``, OpenRouter ``sk-or-``, xAI ``xai-``, BaseCradle
#: ``bc_uat_``/``bc_isk_``, refuseless ``abl_``, Perplexity ``pplx-``, an ntfy access token
#: ``tk_``), the box's (GitHub ``gh?_`` and fine-grained ``github_pat_``, Google ``AIza``, Hugging
#: Face ``hf_``, Replicate ``r8_``, Steel ``ste-``, a Better Stack heartbeat URL, an unanchored
#: ``api_key=``), and the generic bearer and key-in-query forms. A vendor key is covered only when
#: its shape can be stated from the vendor's own word (issue #856): refuseless's ``abl_`` plus 48
#: alphanumerics was read off two real keys, ntfy's ``tk_`` plus 29 is its documentation's, and
#: Perplexity's ``pplx-`` prefix is its documentation's with gitleaks's 48 alphanumerics. Each of
#: the three takes a minimum run of 20, under its vendor's length, as ``AIza``, ``hf_``, ``r8_`` and
#: ``ste-`` do. ntfy generates a token from lowercase letters and digits, and its validator also
#: admits capitals, ``_`` and ``-`` (``^tk_[-_A-Za-z0-9]{29}$``, ntfy's ``user/util.go``), which is
#: the run ``tk_`` takes. A generated token with no digit, about 1 in 12,500, is the word residual
#: below when glued to a letter. A key with no prefix of its own (Wiro's) has no shape a prefix rule
#: can match; it is covered where it travels, as an ``x-api-key`` header value (`_X_API_KEY`,
#: issue #861).
#:
#: **A vendor prefix inside a word is a word, not a credential** (issue #794), and the test is
#: `_is_word`, never a left boundary. A boundary would be a list of the contexts in which
#: redaction stops, and every serialization adds one: a key glued to a letter or digit is not a
#: shape any vendor issues, but it is one a percent-encoding (``Bearer%20sk-…``), a backslash
#: escape (``\nsk-…``), an ANSI color code (``ESC[33msk-…``) or Chinese text (``密钥sk-…``)
#: produces. So a prefixed match is kept only when **both** hold: a letter, digit or combining mark
#: precedes it, **and** its run after the prefix holds no digit and no uppercase letter. A random key
#: of a vendor's length holds one of them with overwhelming certainty; ``task-specification``,
#: ``disk-quota-exceeded`` and ``risk-assessment-pending`` hold neither. The two residuals are
#: stated rather than hidden: a glued word whose run holds a digit or a capital is still redacted
#: (the scrub errs toward redaction), and a glued key made only of lowercase letters, ``_`` and
#: ``-`` is kept. The rules are spelled once, in `_PREFIXED`, as a prefix, the class of its run and
#: the run's minimum length. `_PREFIX` can strip a longer prefix than the alternative that matched
#: (``xsk-or-…`` matched as ``sk-``), and that never changes the verdict: every prefix is lowercase
#: letters, ``_`` and ``-``, which are never evidence of a key.
#:
#: **A narrow run never swallows the head of a key glued after it** (issue #858). A run whose class
#: lacks ``_`` or ``-`` once took the letters of a following key's prefix (``hf_…aghp_ABC…`` took
#: ``…agh``) and stopped at its ``_``, so the rest of the second key matched nothing, and a first
#: match kept as a word kept the second key with it. So a narrow run (`_rule`) first tries to end,
#: as early as it can, where a **whole key by its own rule** begins (`_GLUED_KEY`), and then takes
#: everything after it in the widest class, so a third key glued on is redacted with the second;
#: only when no glued key follows does it match as it always did. That is a negative lookahead
#: written without one: the box's ``ai_scrub`` is VRL, whose regex has no lookaround, and mirrors
#: this pattern. A match that took a glued key is never kept as a word (`_is_word`), so nothing
#: redacted before is redacted less: a match only grows, and what it grows over is redacted with it.
#: The cost is an over-redaction in the rare glued case: a ``-word`` glued after the second key goes
#: with it, and so does a lowercase word that held a whole key's shape. A wide run already takes a
#: glued key whole.
_WIDE = "[A-Za-z0-9_-]"
_PREFIXED = tuple(
    (rule["prefix"], rule["run"], rule["minimum_run"]) for rule in _section("vendor_keys")["rules"]
)
_PREFIX = re.compile("|".join(f"(?:{prefix})" for prefix, _, _ in _PREFIXED))
_GLUED_KEY = "|".join(f"(?:{prefix}){run}{{{least}}}" for prefix, run, least in _PREFIXED)


def _rule(index: int, prefix: str, run: str, least: int) -> str:
    """One prefix rule's pattern: a wide run as written, a narrow one ending where a glued key begins.

    The glued alternative is captured as ``glued<index>``, so `_is_word` can tell that a match holds
    a second key and is never a word."""
    if run == _WIDE:
        return f"(?:{prefix}){run}{{{least},}}"
    glued = f"(?P<glued{index}>{run}{{{least},}}?(?:{_GLUED_KEY}){_WIDE}*)"
    return f"(?:{prefix})(?:{glued}|{run}{{{least},}})"


_PREFIX_RULES = re.compile("|".join(_rule(i, *rule) for i, rule in enumerate(_PREFIXED)))

#: The rules anchored on a literal of their own — an ``x-api-key`` header, a key in a query, an
#: ``api_key=`` assignment, a bearer header — each redacted wherever it matches. **Every rule reads
#: the text as it came, and what the scrub takes is the union of what each rule takes** (`scrub`,
#: issue #929): no rule is ever shown another's ``[redacted]``, so no order among the rules can make
#: one take less than it takes alone. The rules once ran as passes, each over the last one's output,
#: and every leak that order made is the reason they do not: ``task-runner-api-key=…`` consumed as
#: the prefix run ``sk-runner-api-key``, its value matched by nothing; ``Bearer AB_TOKEN=secretsecret``
#: redacted to ``[redacted]=secretsecret``, whose name no later pass could see; a run of scheme words
#: split by the bearer rule (``A_TOKEN=Bearer x.Bearer 'eyJ…'``), the token left after the split; and
#: a marker written inside an enclosing value's open quote (``A_TOKEN=='\X_API_KEY=x-api-key: eyJ…``),
#: whose own quotes moved that quote's end and left the token outside every value.
#:
#: **An assignment's value may open with a ``"``, and a bearer header glued to a value goes with it**
#: (the review of #857): ``API_KEY="…"`` once matched nothing, because the value could not start at
#: the quote, and ``api_key=KBearer eyJ…`` or ``?token=KBearer eyJ…`` ended the value at the scheme
#: word and left its token to no rule. Each value is two alternatives, the first a value ending in a
#: glued ``bearer`` and its token, written without lookaround for the box's VRL. **An ``api_key=``
#: value may open with an escaped quote, at any depth, and ends at its escaped close** (issue #934):
#: ``api_key=\"K9…\"`` once matched ``api_key=\`` alone and shipped the key, and in a JSON string
#: (``{"h":"api_key=\"K9…\""}``) the line no longer parsed. A quote is escaped by an odd run of
#: backslashes; after an even run it is a real quote, the backslashes escaping each other
#: (``{"h":"api_key=\\","k":"v"}``), and is never taken as an opener. The value's run still stops at
#: the ``"``. **Whatever the value opened with, an odd run of backslashes before that quote is left
#: whole** (`_literal_end`, issue #937): the run escapes the quote, how much of it is the value's own
#: depends on a depth no reading of the run can tell, and every JSON string the line held parses only
#: while it stays. So the key goes, and no string loses its close to the run. Until
#: #937 a value with no escaped opener took the run, the escape of the line's own closing quote with
#: it (``{"log": "{\"h\":\"api_key=x\\\\\"}"}``), and the line no longer parsed.
#:
#: **An opener at the close of the string it sits in opens nothing** (`_closes`, issue #939). The
#: ``api_key=`` and header values may open with a ``"``, so where the label ends a JSON string, the
#: string's own close was read as the opener and the value ran on into the line's structure:
#: ``{"h":"api_key=","k":"v"}`` scrubbed to ``{"h":"[redacted]"k":"v"}``. A close is followed by
#: structure, and a value that is structure and nothing else is no key, so such a match is no value.
#: **A key in a query still takes the close** (``{"h":"url?api_key=K9…","k":"v"}`` scrubs to
#: ``{"h":"url[redacted]``): its run takes a ``"``, and stopping it at one gave up keys the run
#: took, a value in doubled CSV quotes among them, for a parse no reader in the fleet performs.
#:
#: **A literal rule reads on through a label its value ends in** (`_literal_spans`): a value stops
#: where its run does (at a blank, a ``"`` or a ``&`` for ``api_key=``; a blank or a ``&`` for a
#: query; a blank, a quote, a backslash or a ``&`` for a header), and the label of the next value can stand just before that stop,
#: so the value ends in the next label (``api_key=x,api_key="eyJ…"``, whose value is ``x,api_key=``
#: up to the quote; ``x-api-key: "x-api-key": "K9…"``, the review of #929). Each search starts past
#: the last match, so the value after that label once went to no rule. The span now ends where the
#: last such label's own reading does, as the union of every label's own reading would.
#:
#: **An ``x-api-key`` header value is redacted by its name, never its shape** (issue #861), because
#: the vendor that sends a key there states no shape for it: Wiro's documentation gives its key no
#: prefix, length or character set. The name is ``x-api-key`` (any case, ``_`` for either hyphen)
#: followed by ``:`` or ``=>`` (a header dump, a Ruby hash), or by a quote, escaped or not, and then
#: ``:``, ``=``, ``=>`` or ``,`` (``"x-api-key": "…"``, JSON inside a JSON string, a
#: ``('x-api-key', '…')`` header tuple); the value may open with a quote, an escaped quote, a bytes
#: literal's ``b'``, or bearer scheme words, and runs to the next space, quote, backslash or ``&``,
#: since a key of no stated shape may hold anything else. **A bearer header glued to the value is taken
#: with it** (``x-api-key: KBearer eyJ…``): the value would otherwise end at the scheme word and
#: leave its token to no rule, the class `_TRAILING_BEARER` closes for a heartbeat URL. The
#: unquoted ``X-API-Key=…`` is left to the ``api_key=`` rule below, which always took it with the
#: wider value it allows. The header's name goes with its value. A bare ``x-api-key`` with no value
#: is a word. A value its label opened with a quote is also read to that quote's close
#: (`_whole_value_spans`, issue #1055).
#: Wiro's signing secret is never sent (its ``x-signature`` is an HMAC keyed on the API key), so
#: there is nothing more to match.
#:
#: **A label that ends in a credential's name keeps it** (``OPENAI_API_KEY=…``, ``?ACCESS_TOKEN=…``,
#: ``X-API-KEY=…``): where the assignment rule finds a name ending at the label's ``=``, the label
#: stays and its value becomes `REDACTED_VALUE`, as every credential-named assignment's does; any
#: other label (``api_key=``, ``?token=``) goes with its value as ``[redacted]``.
#:
#: **A quote is escaped at any depth, in the header's label and its value's opener alike** (issue
#: #935): JSON inside two nested JSON strings writes ``\\\"`` (three backslashes), and a header
#: escaped that deep once matched neither, so the whole header shipped. **Both read their quote
#: after any run of backslashes**, as the servers' header reading does, so the harness never takes
#: less than they do: the label since issue #1055 (after an even run the name is ``x-api-key\`` and
#: its value goes all the same, the value of a field named all but exactly the header), and the
#: value's opener since issue #1057 (`_X_API_OPENER`), where ``x-api-key: \\"K9…`` once shipped
#: whole while the servers took it. The value's run stops at a backslash, so an escaped close stays
#: as deep as it came. **The stated cost** (issue #1057, the capital's decision: a record that stops
#: parsing is a cost, a shipped key is a leak): after an even run the quote is a real one, the close
#: of the string the header stands in, and it is read as the value's opener. Where structure and
#: the next string's quote follow it, it opens nothing (`_closes`, issue #939) and the string keeps
#: its close (``{"h":"x-api-key: \\","k":"v"}``); before a number, a literal, an object or an array
#: (``["x-api-key: \\",1]``) that string loses its close and the record no longer parses, as one
#: whose value ended in no backslash at all (``["x-api-key: ",1]``) already did not.
#:
#: **The ``api_key=`` opener and a JSON member's read a quote after none or an odd run** (`_ESCAPE`,
#: issues #934 and #943): after an even run the quote is a real one (``{"h":"api_key=\\","k":"v"}``),
#: never taken. **The even-run reading is exact for the outermost string only**: one encoding pass turns a run of
#: ``n`` before a quote into ``2n + 1``, so an inner string whose value ends in an even run reaches
#: the text as an odd one, and its real close is read as an opener. Where structure and the next
#: string's quote follow that close, the opener opens nothing (`_closes`, issue #939) and the inner
#: string keeps it; before a number, a literal, an object or an array the outermost string parses
#: and that inner string loses its close. A quote escaped at every level
#: is a run of exactly ``2**d - 1``, a set no regular expression states for every depth.
_ESCAPE = r"(?:\\(?:\\\\)*)?"

#: **A gap is skipped wherever a rule skips a blank, and after every separator a value is anchored
#: to** (issue #1035): a run of whitespace (`str.isspace`, a non-breaking space and the Unicode
#: line separators included) and C0 and C1 control characters, DEL among them. That is exactly what
#: the log renderer flattens to one space before it scrubs (`_observability._flatten`), so a rule
#: reads a value the same whether its writer flattened the text first (a log line) or scrubbed it
#: first (memory, the transcript, a capture file). Until #1035 the assignment rule took a value only
#: when it followed the ``=`` directly, so ``A_TOKEN=<TAB>…`` was redacted where it was scrubbed raw
#: and written in full on a log line, whose renderer had made the tab a space first; and the rules
#: that skipped blanks skipped no control character, so a scrub-first path left ``Bearer <ESC>eyJ…``
#: whole. The cost is stated: a word of prose after a separator and a gap is read as its value
#: (``set PASSWORD= then restart`` loses ``then``), as it always was with no gap.
_GAP_CHAR = r"[\s\x00-\x1f\x7f-\x9f]"
_GAP = re.compile(_GAP_CHAR + "*")
_ONE_GAP_CHAR = re.compile(_GAP_CHAR)
_BEARER_SHAPE = _section("bearer")
_SCHEME_LETTERS = _BEARER_SHAPE["scheme"]
_SCHEME = f"(?i:{_SCHEME_LETTERS})"
_TOKEN = f"{_BEARER_SHAPE['token']}{{{_BEARER_SHAPE['minimum_token']},}}"
_X_API_LABEL = rf"(?i:{_names('headers')})(?:\\*[\"']{_GAP_CHAR}*(?:=>|[:=,])|{_GAP_CHAR}*(?::|=>))"
_X_API_OPENER = rf"{_GAP_CHAR}*(?:b?\\*[\"']{_GAP_CHAR}*)?"
_X_API_RUN = r"[^\s\"'&\\]"
_SCHEME_WORDS = rf"(?:{_SCHEME}{_GAP_CHAR}+)*"
_X_API_KEY = re.compile(
    f"{_X_API_LABEL}(?P<opener>{_X_API_OPENER})(?P<value>{_SCHEME_WORDS}"
    rf"(?:{_X_API_RUN}*?(?P<glued>{_SCHEME}){_GAP_CHAR}+{_TOKEN}{_X_API_RUN}*|{_X_API_RUN}+))"
)
_QUERY_LABEL = rf"[?&](?i:{_names('query_parameters')})="
_QUERY_RUN = r"[^&\s]"
_QUERY = re.compile(
    f"(?P<label>{_QUERY_LABEL}){_GAP_CHAR}*(?P<value>{_SCHEME_WORDS}"
    rf"(?:{_QUERY_RUN}*?(?P<glued>{_SCHEME}){_GAP_CHAR}+{_TOKEN}{_QUERY_RUN}*|{_QUERY_RUN}+))"
)
_API_KEY_LABEL = rf"(?i:(?:{_names('api_key_assignment')})=)"
_API_KEY_OPENER = f'{_GAP_CHAR}*(?:{_ESCAPE}"{_GAP_CHAR}*)?'
_API_KEY_RUN = r"[^&\s\"]"
_API_KEY = re.compile(
    f"(?P<label>{_API_KEY_LABEL})(?P<opener>{_API_KEY_OPENER})(?P<value>{_SCHEME_WORDS}"
    rf"(?:{_API_KEY_RUN}*?(?P<glued>{_SCHEME}){_GAP_CHAR}+{_TOKEN}{_API_KEY_RUN}*|{_API_KEY_RUN}+))"
)

#: **A credential-named JSON member's string value** (issue #943, @origin, 2026-11-19): a member
#: whose name is exactly ``api_key``, ``apikey``, ``access_token``, ``refresh_token``,
#: ``client_secret``, ``password``, ``secret`` or ``authorization``, in any case, with ``-``, ``_``
#: or nothing between the words. The list is exact by his decision: never a bare ``key`` or
#: ``token``, names that are everywhere and almost never a secret. The name and the value's quotes
#: stay, and the value goes, read to the string's close (`_string_close`), so the line still parses.
#: The member's quotes are escaped at any depth (`_ESCAPE`), the name's and the value's opener alike
#: (``{"log": "{\\"password\\": \\"…\\"}"}``), and the run before the name's opening quote is taken
#: whole, never from inside a longer one. A value that is not a string (a number, ``null``, an
#: object, an array) is left alone, and only ``"`` quotes a member: a Python ``repr``'s
#: ``{'password': '…'}`` is no JSON member.
_MEMBER_NAME = f"(?i:{_names('json_members')})"
_MEMBER = re.compile(
    rf'(?<!\\)(?P<escape>{_ESCAPE})"{_MEMBER_NAME}(?P=escape)"{_GAP_CHAR}*:{_GAP_CHAR}*(?P=escape)"'
)
#: What ends a JSON string's reading (`_string_close`): its quote, a backslash to weigh, or a C0
#: record break, where one that never closed ends. **Never another control character** (issue
#: #1035): a colored dump on a path that scrubs raw text holds an ESC inside the value
#: (``"password": "<ESC>[1m<ESC>[33mK9…"``), and a reading that ended at it kept the rest. A record
#: break outside C0 (``\x85``, U+2028, U+2029) was always read as the string's text, and still is.
_STRING_STOP = re.compile(r'["\\\n\r\x00\x0b\x0c\x1c-\x1e]')

#: Where a member's reading stopped before #1035 (`_members`): at a C0 control character in its
#: value, or, in its separator, at a gap character that is no whitespace, which matched nothing.
_CONTROL_CHAR = re.compile(r"[\x00-\x1f]")
_UNSKIPPED = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f]")
_BACKSLASHES = re.compile(r"\\*")


def _string_close(text: str, at: int, escape: int, stop: int | None = None) -> tuple[int, int]:
    """Where the JSON string whose value starts at `at` ends, and where the text after it resumes:
    the start of the run of `escape` backslashes before its closing quote and the place past that
    quote, or, when the string never closes, `stop` (the text's end when ``None``) or the first
    C0 record break before it (`_STRING_STOP`), twice.

    A string ``d`` levels deep opens with a quote escaped by ``escape = 2**d - 1`` backslashes. One
    encoding pass turns a run of ``n`` before a quote into ``2n + 1``, so its close is a quote after
    a run of ``escape + (2 * escape + 2) * m``, the ``m`` being the escaped backslashes that end the
    value, and a quote inside the value after a run ``2**d`` longer than one of those, never one. The
    value's own escaped backslashes before the close go with it, and the close's own run stays, so
    every string the line holds parses as it did. An escape no depth gives (five backslashes) is read
    by the same arithmetic, and a value that never closes runs to the stop: a reading that takes
    more costs a field, and one that takes less a secret."""
    end = len(text) if stop is None else stop
    while (found := _STRING_STOP.search(text, at, end)) is not None:
        i = found.start()
        if text[i] not in '"\\':
            return i, i  # a record break
        run_end = _BACKSLASHES.match(text, i, end).end()
        run = run_end - i
        if run_end < end and text[run_end] == '"':
            if run >= escape and (run - escape) % (2 * escape + 2) == 0:
                return run_end - escape, run_end + 1
            run_end += 1
        at = run_end
    return end, end


def _members(text: str, stop: int | None = None) -> Iterator[tuple[int, int, int]]:
    """Every credential-named JSON member in ``text[:stop]`` (`_MEMBER`), in order: where it starts,
    where its value starts and where the value's close begins (`_string_close`). Each search goes
    on past the last close, so a name inside a value is that value's text, a closing quote never
    opens the next name (the backslashes the value loses before it would let a second scrub read
    one there), and the text is read once.

    **A value that opens with a gap is read past it** (`_GAP`, issue #1035): a C0 control
    character once ended a string's reading, so one right after the opening quote
    (``"password": "<ESC>[33mK9…"``, a colored dump on a path that scrubs raw text) ended the value
    before its first character. The gap goes with the value; a value that is all gap is
    empty. **The next search goes on from where the reading before #1035 did**, when that was
    earlier: at the first C0 control character in the value, or the first gap character in the
    separator that no ``\\s`` matched. A value read past one can end at a quote that also opens the
    next member's name (``"api_key": "<TAB>x"password": "K9…``), and a member the old reading found
    must still be found, whichever way a malformed text parses."""
    end = len(text) if stop is None else stop
    pos = 0
    while (match := _MEMBER.search(text, pos, end)) is not None:
        begin = _GAP.match(text, match.end(), end).end()
        close, pos = _string_close(text, begin, len(match.group("escape")), end)
        diverged = (
            _UNSKIPPED.search(text, match.start(), match.end()),
            _CONTROL_CHAR.search(text, match.end(), close),
        )
        if places := [found.start() for found in diverged if found is not None]:
            pos = min(places)
        yield match.start(), match.end(), close  # a value all gap ends where its gap does


def _member_spans(text: str) -> Iterator[tuple[int, int]]:
    """Every credential-named JSON member's string value in `text`, from where it starts to where
    its close begins, a value that is empty, or all gap and closed, giving no span."""
    return (
        (start, end)
        for _, start, end in _members(text)
        if end > start and not (_GAP.match(text, start, end).end() == end and _closes_at(text, end))
    )


def _closes_at(text: str, at: int) -> bool:
    """Whether a member value `_members` read ends at its closing quote (or the backslashes that
    escape it), not at a record break or the text's end, where it is open and goes."""
    return text[at : at + 1] in ('"', "\\")


#: What follows the close of a JSON string, at any depth of nesting: a ``,`` or a ``:`` before the
#: next member, a ``}`` or a ``]`` ending what holds it (`_closes`).
_STRUCTURE = frozenset(",:}]")

#: How far before a place in a literal rule's span a label that would read on past the span can
#: start (`_literal_spans`): the rule's longest label (``x-api-key=>``, ``?access_token=``,
#: ``api_key=``) and the one scheme word its value may open with glued to it, the blank after that
#: being where the span stops. Only these characters are searched, so each rule stays linear.
_LITERAL_REACH = {
    _X_API_KEY: _longest("headers") + len("=>") + len(_SCHEME_LETTERS),
    _QUERY: len("?") + _longest("query_parameters") + len("=") + len(_SCHEME_LETTERS),
    _API_KEY: _longest("api_key_assignment") + len("=") + len(_SCHEME_LETTERS),
}

#: Each literal rule's value run, which `_past_scheme_gaps` reads after a scheme word's gap.
_LITERAL_RUNS = {
    _X_API_KEY: re.compile(_X_API_RUN + "*"),
    _QUERY: re.compile(_QUERY_RUN + "*"),
    _API_KEY: re.compile(_API_KEY_RUN + "*"),
}

#: A bearer header: the scheme word in any case and its token, which is eight or more token
#: characters, so a diagnosis like "Bearer token missing" keeps its words, or a token that opens
#: with a quote or a substitution (issue #929), taken whole as the shell word it opens
#: (`_shell_word_end`), as a credential's value is read. Quoted, a token is no run of token
#: characters, and ``Bearer 'eyJ…'`` once matched nothing. **A run of scheme words goes with the
#: token after it** (`_bearer_end`).
_BEARER = re.compile(rf"(?P<scheme>{_SCHEME}{_GAP_CHAR}+)(?:{_TOKEN}|[\"'`]|\$['({{]|\\+[\"'])")
_BEARER_TOKEN = re.compile(_TOKEN)
_BEARER_GAP = re.compile(_GAP_CHAR + "+")
_TOKEN_OPENERS = ("'", '"', "`", "$'", "$(", "${")

#: A bearer token in escaped quotes (``"Bearer \\"eyJ…\\""``, JSON inside a JSON string, escaped
#: once or more): the escaped quote and the rest of its word, to the next blank or record break.
#: An escaped quote closes nothing a reader can trust (it may be unbalanced, or cut), so the word
#: is the token, whatever is glued to it, and never more than the word.
_ESCAPED_TOKEN = re.compile("\\\\+[\"'][^\\s\\x00]*")

#: A Better Stack heartbeat URL, whose secret is its path, redacted by the box's rule
#: ``(?:https?://\S*)?/heartbeat/\S+`` (basecradle-router#398): a URL with a scheme from the scheme
#: on, so userinfo before the host (``https://john:…@host/…/heartbeat/…``) never ships; one without
#: (``curl uptime.example.com/api/v1/heartbeat/…``) from ``/heartbeat/`` on, keeping its host, which
#: is not the secret. **On the box it runs first, before every other rule**: a rule that matched
#: first and stopped inside the URL (a bearer run takes ``…https`` and stops at the ``:``) would
#: leave the rest of it, userinfo included, to the scheme-less arm alone. Here every rule reads the
#: text as it came (`scrub`), so no other rule's match can stop inside the URL or hide a run's start.
#:
#: **The box's pattern is not used here, because in `re` it is quadratic**: every ``https?://`` in a
#: space-free run scans to the run's end before it fails, and ``"http://" * 8000`` took 2.9 s. So this
#: pattern matches a whole space-free run that holds ``/heartbeat/`` and something after it, and only
#: from the run's start: the lookbehind fails at once everywhere else, and each run is scanned once.
#: `_heartbeat` then cuts the run where the box's pattern would have begun its match, which is the
#: leftmost of the run's first ``/heartbeat/`` and its first scheme that ends before the run's last
#: ``/heartbeat/`` with a character after it. The box's match runs to the end of the run, as this one
#: does, so the bytes redacted are the box's — with one addition, `_TRAILING_BEARER`.
_HEARTBEAT = _section("heartbeat_url")["path"]
_HEARTBEAT_RUN = re.compile(r"(?<!\S)\S*" + re.escape(_HEARTBEAT) + r"\S+")
_URL_SCHEME = re.compile(r"https?://")

#: A bearer scheme word ending a heartbeat run, which `_heartbeat` keeps so the bearer rule still
#: sees it beside its token in the next run. Taken to the run's end, the word went with the URL and
#: left the token with no rule to match it: compact JSON (``{"url":"https://h/heartbeat/K9",
#: "auth":"Bearer eyJ…"}``) and a query value ending ``…&access_token=Bearer eyJ…`` shipped the
#: token, on the box as well. Not glued to a letter or digit, so a heartbeat secret that merely ends
#: in those letters is never shortened into a kept word.
_TRAILING_BEARER = re.compile(rf"(?<![A-Za-z0-9]){_SCHEME}\Z")

# --- a private key in its armor (issue #1039) ------------------------------------------------------
#
# A private key is recognised by what it is, never by the name in front of it: an agent's model
# printed a payment secret into its own transcript on this fleet, and it was a PEM private key, many
# lines between a BEGIN line and an END line (basecradle#934). So the armor is a shape of its own
# (`private_key_armor` in the file), taken whole wherever it stands. Three readings, each linear:
#
# - **Closed**: a BEGIN line and the first END line after it, whole, whatever stands between them
#   (headers, a checksum, escaped line breaks, a line a log renderer flattened), when the END line
#   ends within `_ARMOR_REACH` of the BEGIN line's first dash and no other BEGIN line comes first.
#   The END line's label need not be the BEGIN line's: no reader of the file has backreferences.
# - **Opens and never closes** (a reply cut off inside the key, a truncated paste, or an armor too
#   long for the closed reading): the BEGIN line, its header lines (`_ARMOR_HEADERS`: ``Comment:``,
#   ``Proc-Type:``, when a body line follows them), and the body after them, each line a run of
#   `_ARMOR_BODY_LINE` or more body characters (`_ARMOR_BODY_UNIT`) after a separator
#   (`_ARMOR_SEP`). The text after that body is kept as it was, so a lone BEGIN line quoted in
#   prose costs that line, each word of sixteen or more body characters that follows it with only
#   blanks or line breaks between, and up to `_ARMOR_HEADER_LINES` lines opening with a header's
#   name before such a word. A cut key's last line, if shorter than that, is kept.
# - **Closes and never opened** (the resume of a reply whose saved fragment already lost its BEGIN
#   line, issue #1020): the END line and the body before it, the line beside it of any length (a
#   last line, an OpenPGP checksum, and when it is a checksum the line before it too) and each
#   line before that of `_ARMOR_BODY_LINE` or more, read backwards across raw and escaped line
#   breaks alike, no further than `_ARMOR_REACH`. A line read back never starts inside a JSON escape
#   (`_inside_an_escape`), so the marker written for it never leaves a lone backslash behind it.
#
# Each reading also takes the escaped line breaks right after it (`_ESCAPED_BREAKS`). A public key
# and a certificate are not secrets, and their armor is not matched.
_ARMOR = _section("private_key_armor")
_ARMOR_LABEL = _ARMOR["label"]
_ARMOR_BEGIN = re.compile(f"-----BEGIN {_ARMOR_LABEL}-----")
_ARMOR_END = re.compile(f"-----END {_ARMOR_LABEL}-----")
_ARMOR_REACH = _ARMOR["maximum_length"]
_ARMOR_BODY_CHAR = _ARMOR["body"]
_ARMOR_BODY_LINE = _ARMOR["minimum_body_line"]
#: The letters of JSON's two-character escapes for a whitespace character (``\\n``, ``\\r``,
#: ``\\t``, ``\\f``), each a gap character written escaped (issue #1053). ``\\b`` is not one:
#: a backspace is a control character, never a blank a writer joins lines with.
_ESCAPED_GAP_LETTERS = "nrtf"
#: What separates two lines of an armor's body: a gap character, or one written escaped after any
#: number of backslashes, as a JSON capture file writes one (``\\n``; ``\\t``, between lines a
#: sender joined with tabs).
_ARMOR_SEP = rf"(?:{_GAP_CHAR}|\\+[{_ESCAPED_GAP_LETTERS}])"
#: One character of an armor's body line: a `body` character, or a ``/`` written escaped after any
#: number of backslashes (issue #1053). PHP's ``json_encode`` writes every ``/`` as ``\\/``, and
#: base64 uses ``/``, so a key a PHP sender wrote holds one on most of its lines. Either counts
#: once toward `_ARMOR_BODY_LINE`, and the backslashes always go with their ``/``.
_ARMOR_BODY_UNIT = rf"(?:{_ARMOR_BODY_CHAR}|\\+/)"
_ARMOR_BODY_AFTER = re.compile(f"(?:{_ARMOR_SEP}+{_ARMOR_BODY_UNIT}{{{_ARMOR_BODY_LINE},}})*")
_ARMOR_BODY_CHARS = re.compile(_ARMOR_BODY_CHAR)
#: An armor's header lines right after its BEGIN line (RFC 1421's ``Proc-Type:``, RFC 4880's
#: ``Comment:``), at most `_ARMOR_HEADER_LINES` of them: each after exactly one line break, raw or
#: escaped (a CR LF counts once), so prose after a lone BEGIN line on the same line, or after a
#: blank line, is never one.
#: Its value ends at a line break, raw or escaped; a backslash before anything else is its text.
#: They are taken only when a body line follows them (`_armor_spans`).
_ARMOR_HEADER_LINES = 8
_ARMOR_HEADERS = re.compile(
    rf"(?:(?:\r\n|[\r\n]|\\+r\\+n|\\+[nr]){_ARMOR['header']}:[ \t](?:[^\r\n\\]|\\+[^\\nr\r\n])*)"
    rf"{{0,{_ARMOR_HEADER_LINES}}}"
)
#: An OpenPGP armor checksum (RFC 4880 6.2): ``=`` and four base64 characters, a line of its own;
#: a ``/`` among them may be written escaped, as in a body line.
_ARMOR_CHECKSUM = re.compile(r"=(?:[A-Za-z0-9+/]|\\+/){4}")


def _armor_spans(text: str) -> list[tuple[int, int]]:
    """Every private key's armor in `text`, in order, by the three readings above: from each BEGIN
    line, closed or not, and back from each END line. Added to the rules' redactions after they are
    merged (`_with_spans`)."""
    if "-----" not in text:
        return []
    spans: list[tuple[int, int]] = []
    begins = list(_ARMOR_BEGIN.finditer(text))
    for k, begin in enumerate(begins):
        reach = begin.start() + _ARMOR_REACH
        if k + 1 < len(begins):
            reach = min(reach, begins[k + 1].start())
        if (end := _ARMOR_END.search(text, begin.end(), max(begin.end(), reach))) is not None:
            spans.append((begin.start(), _escaped_breaks_after(text, end.end())))
        else:
            headers = _ARMOR_HEADERS.match(text, begin.end()).end()
            if (body := _ARMOR_BODY_AFTER.match(text, headers).end()) == headers:
                body = _ARMOR_BODY_AFTER.match(text, begin.end()).end()  # no body: no headers
            spans.append((begin.start(), _escaped_breaks_after(text, body)))
    for end in _ARMOR_END.finditer(text):
        floor = max(0, end.start() - _ARMOR_REACH)
        start = _armor_body_before(text, end.start(), floor)
        spans.append((start, _escaped_breaks_after(text, end.end())))
    spans.sort()
    return spans


#: The escaped line breaks an armor's span takes after it (``\\n``, as a JSON string ends a key
#: with one), so a credential's marker written for it stands before the string's closing quote,
#: where a second reading of the marker stops, and never reads on into the rest of the record.
_ESCAPED_BREAKS = re.compile(r"(?:\\+[nr])*")


def _escaped_breaks_after(text: str, at: int) -> int:
    return _ESCAPED_BREAKS.match(text, at).end()


def _armor_body_before(text: str, at: int, floor: int) -> int:
    """Where the body before an END line at `at` starts: each line read backwards after its
    separator, the one beside the END line of any length (and the one before it too when that one
    is an OpenPGP checksum, `_ARMOR_CHECKSUM`), each earlier one of `_ARMOR_BODY_LINE` or more,
    read back no further than `floor`; `at` itself when no separator and body line stand before it.
    """
    start = at
    least = 1
    while True:
        line_end = _armor_sep_before(text, start, floor)
        if line_end == start:
            return start
        line_start, length = _armor_line_before(text, line_end, floor)
        if length < least:
            return start
        beside = start == at
        checksum = beside and _ARMOR_CHECKSUM.fullmatch(text, line_start, line_end) is not None
        start, least = line_start, 1 if checksum else _ARMOR_BODY_LINE


def _armor_line_before(text: str, line_end: int, floor: int) -> tuple[int, int]:
    """Where the body line that ends at `line_end` starts, read back no further than `floor`, and
    how many body characters it holds (`_ARMOR_BODY_UNIT`: an escaped ``/`` counts once, and its
    backslashes go with it). Of the places the run of body characters could start, the line starts
    at the first that is not inside a JSON escape (`_inside_an_escape`): never on an escape's letter
    (the ``n`` of ``\\n``, the ``t`` of ``\\t``, the ``u`` of ``\\u00e9``), and never on one of
    a ``\\u`` escape's four digits."""
    starts: list[int] = []
    at = line_end
    while at > floor and _ARMOR_BODY_CHARS.match(text, at - 1):
        at -= 1
        if text[at] == "/":
            while at > floor and text[at - 1] == "\\":
                at -= 1
        starts.append(at)
    for length in range(len(starts), 0, -1):
        if not _inside_an_escape(text, starts[length - 1]):
            return starts[length - 1], length
    return line_end, 0


#: The hexadecimal digits of a ``\\u`` escape.
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _inside_an_escape(text: str, at: int) -> bool:
    """Whether `at` stands inside a JSON escape: the text before it ends with a backslash, or with
    a backslash, a ``u`` and at most three hexadecimal digits. A backslash before the backslash
    (``\\\\u00e9``) changes nothing, as at every depth of escaping the armor reads.

    It reads past the reading's reach (at most five characters before `at`), because it only
    ever refuses a start and never takes anything: a body read back to its full reach can stop
    right after a backslash, and judging the reach as the text's start split the escape there."""
    if at > 0 and text[at - 1] == "\\":
        return True
    digits = at
    while digits > 0 and at - digits < 4 and text[digits - 1] in _HEX_DIGITS:
        digits -= 1
    return at - digits < 4 and digits >= 2 and text[digits - 1] == "u" and text[digits - 2] == "\\"


def _armor_sep_before(text: str, at: int, floor: int) -> int:
    """Where the run of armor separators (`_ARMOR_SEP`) that ends at `at` starts, read backwards
    no further than `floor`."""
    while at > floor:
        if _ONE_GAP_CHAR.match(text, at - 1):
            at -= 1
        elif text[at - 1] in _ESCAPED_GAP_LETTERS and at - 1 > floor and text[at - 2] == "\\":
            at -= 2
            while at > floor and text[at - 1] == "\\":
                at -= 1
        else:
            break
    return at


# --- credential-named assignments (issue #918, basecradle#877) ---------------------------------
#
# The value of every assignment whose name names a credential is redacted, whatever the value looks
# like and whatever quoting surrounds it: the name stays, the value becomes `REDACTED_VALUE`. "Names
# a credential" is the NOC's log-store canary's definition, its `credential_assignment` rule
# (basecradle-noc `observability/log-canary.json`), never a list of this package's own:
#
#     [A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)(_BASE)?=[ ]*[^ ",}]{8,}
#
# `tests/conftest.py` holds that pattern byte for byte, and the tests hold the pieces below to it:
# the words, the tail, the value's stop characters and its floor must spell it exactly, the name
# pattern must end at exactly the canary's `=`s, and the canary's own pattern is the oracle every
# scrubbed text is checked against. The router renders by the same definition (basecradle-router
# #491, `logfmt.redact_credentials`; its widened copy moves in basecradle-router#504), so both
# writers on a box leave the same bytes where a value stood. The definition was widened by `@origin`'s decision on basecradle-noc#1547 (2026-11-17,
# issue #927): a name needs no capital before its word, so a bare ``PASSWORD=`` is one, and
# ``_BASE`` is the one tail allowed after the word (``SECRET_KEY_BASE=``, the Rails master secret's
# name); no other tail, so ``GH_TOKEN_FILE=`` and ``GH_TOKENS=`` name no credential.

#: The words that make a name a credential's, in the canary's order.
_ASSIGNMENT = _section("credential_assignment")
CREDENTIAL_WORDS = tuple(_ASSIGNMENT["words"])

#: The one tail a credential's name may carry after its word, as the canary's optional group.
CREDENTIAL_TAIL = _ASSIGNMENT["tail"]

#: The canary reads a value as a run of anything but these, at least `CANARY_VALUE_FLOOR`
#: characters long, from the character after the ``=``.
CANARY_VALUE_STOPS = _ASSIGNMENT["value_stops"]
CANARY_VALUE_FLOOR = _ASSIGNMENT["value_minimum_length"]

#: The name pattern's word and tail, as one group: a credential word and, optionally, its tail.
_WORD_AND_TAIL = "(?:" + "|".join(CREDENTIAL_WORDS) + f")(?:{CREDENTIAL_TAIL})?"

#: A credential name, up to the ``=`` it is assigned with. The canary's own name pattern,
#: ``[A-Z0-9_]*(…)(_BASE)?=``, run unanchored in a backtracking engine such as Python's `re` tries
#: every start inside a run of name characters and is quadratic in it. This spelling matches before
#: exactly the same ``=``s (pinned against the canary's pattern by a test) and is linear: it starts
#: only where a run of name characters starts, and extends lazily to a credential word and its
#: optional tail. A run holds at most one ``=``, at its end, so one start per run finds every name.
CREDENTIAL_NAME = r"(?<![A-Z0-9_])[A-Z0-9_]*?" + _WORD_AND_TAIL + "="
_CREDENTIAL_NAME = re.compile(CREDENTIAL_NAME)

#: What stands where a credential's value stood — the router's marker, byte for byte. It must read
#: as one value to the redactor and as no value to the canary: a single-quoted word, so scrubbing
#: it again leaves it as it is, with a space at its fourth character, so the canary's run after the
#: ``=`` is ``'<a``, far under its floor, whatever follows. `scrub`'s own ``[redacted]`` would not
#: do: ten characters the canary reads as a value, so ``GH_TOKEN=[redacted]`` is a finding.
REDACTED_VALUE = _MARKERS["redacted_value"]

#: Every character journald, or Python reading a line, starts a new record or line at. A quote
#: still open at one of these ends there (`_shell_word_end`), and the canary's run stops there.
_BREAK_CHARS = "\n\r\x00\x0b\x0c\x1c\x1d\x1e\x85  "

#: The canary's value run, where it ends in every record the text can be written into: at one of
#: the canary's own stops, or at a record break, since no record holds a run across one.
_CANARY_RUN = re.compile("[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS) + "]*")

#: The characters that end an unquoted shell word: the shell's blanks and its newline.
_SHELL_BLANKS = " \t\n"

#: The end of a credential name, its ``=`` included: a credential word, the one tail, the ``=``. The
#: canary's name is unanchored, so whatever comes before the word, this is a name's end.
_NAME_END = re.compile("(?:" + "|".join(CREDENTIAL_WORDS) + f")(?:{CREDENTIAL_TAIL})?=\\Z")
_NAME_END_REACH = max(len(word) for word in CREDENTIAL_WORDS) + len(CREDENTIAL_TAIL) + 1

# --- the router's reading (basecradle-router `logfmt`, issue #929) --------------------------------
#
# A credential's value is read here exactly as the router reads it (basecradle-router#506 and #510,
# merged as `a8e8f5f`: `logfmt._shell_word_end` and `logfmt._value_end`; issue #934; a JSON-escaped
# quote, basecradle-router#580, read a second time without it, #578 at `443aee6`; issue #1058), so
# both writers on a box leave the same bytes where a value stood; `tests/router_reading.py` carries
# the router's functions verbatim and `tests/test_credential_assignment.py` holds the two readings
# equal on fuzzed text. Two additions
# change nothing the reading returns: `limit`, which only `bounded` passes (the reading goes no
# further than it, and a value that reaches it is reported as ending there), and `opened`, through
# which `_quoted_spans` learns what a word left open at a record break (issue #1039).

#: The depths an escaped quote is read at, each opened by a run of ``2**d - 1`` backslashes: what a
#: JSON writer leaves before a quote it escapes, once and up to three times over. One set for both
#: readings of an escaped quote, a credential's value (`_escaped_quote_end`) and a value a label
#: opens with a quote (`_QUOTED_VALUE`), as the servers read them (basecradle-router#564, #580).
_QUOTE_DEPTHS = (1, 2, 3, 4)
_ESCAPED_QUOTE_RUNS = frozenset(2**depth - 1 for depth in _QUOTE_DEPTHS)

#: What ends a word after a quoted value's close: a blank, a ``,``, ``}``, ``)``, ``]`` or ``;``, or
#: a record break.
_WORD_ENDS = " \t,})];" + _BREAK_CHARS

#: What may follow an escaped quote's close, so that it closes there: a word's end, or the close of
#: the string it stands in (a ``"`` or a backslash), as every close but a raw ``"``'s is read.
_ESCAPED_CLOSE_ENDS = frozenset(_WORD_ENDS + '"\\')

#: What an escaped quote's piece never holds: a record break, a bare ``"``, and what opens a context
#: in the shell word outside every quote (``'``, a backquote, ``(``, which ``$'`` and ``$(`` begin
#: with; ``${`` is the other), so the shell word never reads on past the piece's close.
_ESCAPED_SHUT = frozenset("\"'`(" + _BREAK_CHARS)


def _escaped_quote_end(text: str, at: int) -> int | None:
    """Where the piece an escaped double quote opens at `at` ends, past its close; or ``None`` when
    nothing opens there (issue #1058, basecradle-router#580).

    A whole run of ``2**d - 1`` backslashes (no backslash before it) and a ``"`` opens a
    JSON-escaped piece at depth ``d``, and a quote after exactly that run closes it, where a word's
    end or the string's close follows. Inside it, a backslash run before anything but a quote is the
    piece's, and so is a quote escaped deeper than its own (an odd run longer than the opener's). It
    never crosses a bare ``"``, the line's own, a quote escaped less deeply, or a record break; nor
    anything the shell word would open there (`_ESCAPED_SHUT`, ``${``, a quote after an even run):
    so the shell word only ever ends inside the piece at a blank the piece crosses, and leaves its
    close where the piece does, and the value is never shorter than without it. One that meets any
    of them before its close opens nothing, and the backslash is read as an escape. A run's tail
    opens nothing (``\\\\\\"`` is no depth-1 quote after an escaped backslash), so every place a
    piece of a depth opens stops every reading of that depth: each place is crossed by at most one
    failed reading per depth, and the reading is linear. The router's function of the same name,
    byte for byte in what it returns."""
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


def _shell_word_end(
    text: str,
    start: int,
    limit: int | None = None,
    opened: list[str] | None = None,
    *,
    pieces: bool = True,
) -> tuple[int, bool]:
    """Where the shell word from `start` ends: at a blank outside every quote, or the end.

    One word as the shell reads it, so a value is taken whole whatever surrounds it: a single- or
    double-quoted string, an ANSI-C ``$'…'``, a ``$(…)``, ``${…}`` or ``(…)`` (each nesting as the
    shell's does, quotes inside included), a backquoted command, and a backslash escape (but of a
    tab outside every quote: the backslash is then the word's last character, since the canary's
    run crosses the tab and a scheme word after it is the value's, basecradle-router#502's review).
    Only a space, a tab or a newline ends an unquoted word, as in the shell, so no other character
    can cut a value short. Outside every quote, a JSON-escaped double quote (``\\"``, at any of
    `_QUOTE_DEPTHS`) opens a piece that goes to its close (`_escaped_quote_end`, issue #1058), so a
    value a JSON writer escaped (``API_KEY=\\"a b\\"``) goes whole; the word goes on after the close
    as a shell word, so a ``"`` there (the close of the string the piece stands in) opens a quote, as
    before, and the record after it goes with the value: never shorter than before. A piece that
    never closes, or that holds what the word would open, opens nothing. A quote or a substitution
    still open at a record break ends there: it is prose (an apostrophe, a markdown backquote) far
    more often than a value that spans lines. Iterative, with its own stack, so no depth of nesting
    can exhaust the interpreter's.

    The word also ends just past a credential name's ``=`` that stands outside every quote and
    substitution in it (``x,DB_PASSWORD=…``), and then says so: the rest of the word is that name's
    value. **A name inside a quote is the quote's text** (issue #929): ``A_TOKEN='B_TOKEN=x' next=1``
    keeps ``next=1``, where reading ``B_TOKEN=`` as a name opened a quote at its value's ``'`` and
    took the rest of the line. Returns where the word ends, and whether it ends at a name's ``=``;
    a word still open at `limit` is reported as ending there. With `opened`, a word that ends at a
    record break leaves in it what was still open there, outermost first (`_quoted_spans`).
    """
    stack: list[str] = []  # what closes each open context: ' " ` ) } and $' for ANSI-C
    i = start
    n = len(text) if limit is None else min(limit, len(text))
    while i < n:
        c = text[i]
        top = stack[-1] if stack else ""
        if top and c in _BREAK_CHARS:
            if opened is not None:
                opened[:] = stack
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
                # A backslash before a tab is the word's last character (basecradle-router#502).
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


#: The word `_bearer_end` reads after a token run, to see whether it ends in a scheme word: a
#: token's characters and the ``%``, ``:`` and ``=`` a header value glues them with. A word it
#: stops short of is no loss: the bearer rule's search reads on past the token it took.
_GLUE_RUN = re.compile("[A-Za-z0-9._~+/%:=-]*")

#: A bearer header's scheme word, which is never a credential's whole value: the token after it is
#: (issue #926, basecradle-router#497). The fleet's one definition (docs/telemetry.md → Credential
#: Scrubbing): ``bearer`` in any case, glued to anything before it, so a word is a scheme word when
#: it ends in these six letters, whatever comes before them (``Bearer``, ``abc-bearer``,
#: ``x"q"bearer``, ``(a)Bearer``). The router's `logfmt._SCHEME_WORD`, byte for byte in what it
#: matches (basecradle-router#510, merged as `a8e8f5f`; issue #934).
_SCHEME_WORD = re.compile(_SCHEME)
_SCHEME_WORD_LENGTH = len(_SCHEME_LETTERS)

#: What stands between a scheme word and its token: blanks, never a newline, as the box reads them.
_SCHEME_BLANKS = re.compile("[ \t]+")

#: The characters, beyond a blank, a canary stop and a record break, that a word may not hold
#: unquoted before the tab ahead of a bearer scheme word (basecradle-router#502): a quote's opener, a
#: backslash's escape and a parenthesis, whose reading a regular expression cannot nest. The
#: router's `logfmt.LEAD_OPENERS`, byte for byte.
_LEAD_OPENERS = "'`\\("


def _run_char(but: str = "") -> str:
    """A character of the canary's run (a tab is one), and none of `but`."""
    return "[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS + but) + "]"


#: A word the canary's run crosses whole, and the tabs after it: what stands before a scheme word
#: that a tab glues to a value (``x<TAB>Bearer``, ``'q'<TAB>KBearer``), so the token after that
#: scheme word goes with the value (basecradle-router#502). Its pieces each close inside the run: a
#: bare character, a backslash and the character after it, a single-quoted piece and a backquoted
#: one (in which a backslash escapes), so each piece has one reading and the word one end, the shell
#: word's. A backslash before the tab is the word's last character, as the shell reading has it
#: here (``a\<TAB>Bearer``: the canary's run crosses the tab). A word holding a quote that never
#: closes there, a ``"``, a ``(``, a blank or a stop is no lead word, and no scheme word after it is
#: read as one.
_LEAD_PIECE = (
    "(?:"
    + "|".join(
        [
            _run_char("\t" + _LEAD_OPENERS),  # a bare character: neither a tab nor an opener
            "\\\\" + _run_char("\t"),  # an escape, of a quote or a backslash included
            "'" + _run_char("'") + "*'",  # single-quoted: no escape inside
            "`(?:" + _run_char("`\\") + "|\\\\" + _run_char() + ")*`",  # backquoted
            "\\(" + _run_char("()'`\\") + "*\\)",  # a parenthesis, closed, one level, no quote
        ]
    )
    + ")"
)
_LEAD_WORD = re.compile(f"(?:{_LEAD_PIECE}+\\\\?|\\\\)\t+")


#: Where a marker at a value's head ends it: a blank, a canary stop or a record break after it (the
#: canary's own run ends inside the marker, at its space), so a value redacted where it is bounded
#: and again where it is rendered stays one marker.
_MARKER_ENDS = frozenset("\t" + CANARY_VALUE_STOPS + _BREAK_CHARS)

#: What a word after a tab may not start with, to be reached across it: a blank, a ``,`` or a ``}``
#: (the canary's stops, which end its run and are structure on a JSON line) and a record break, so
#: no word the value reaches this way starts in the next record. A ``"`` may: it opens the word's
#: quoted piece.
_UNREACHED = frozenset(CANARY_VALUE_STOPS.replace('"', "") + _BREAK_CHARS)

#: The tabs a value may open with: the canary's run crosses them to its first word.
_TABS = re.compile("\t*")


def _reached(text: str, at: int) -> bool:
    return at < len(text) and text[at] not in _UNREACHED


def _token_after_a_scheme_word(text: str, floor: int, end: int, gaps: bool = True) -> int | None:
    """Where the token starts, when what was read from `floor` ends at `end` in a bearer scheme word
    (`_SCHEME_WORD`), with a word on its record after its blanks; else ``None``. A value never ends
    between a scheme word and its token, whatever the scheme word is glued to: a word the shell
    reads (``x"q"bearer``), or one a tab glues to the value (``(a)<TAB>Bearer``, the canary's run
    taking the scheme word, basecradle-router#502's review).

    **A gap stands between a scheme word and its token as blanks do** (`_GAP`, issue #1035), so
    ``A_TOKEN=Bearer<NEWLINE>eyJ…`` loses the token on a path that scrubs raw text, as the line a
    renderer flattened it into does; where the gap reaches no token, the router's blanks decide.
    The shell reads a gap character that is no blank as part of the word (``Bearer<CR><LF>,K9…``
    ends its word at the ``<CR>``), so the scheme word is looked for before the gap the word ends in."""
    core = _before_escapes_and_gaps(text, end, floor, escapes=False) if gaps else end
    if core - floor < _SCHEME_WORD_LENGTH or not _SCHEME_WORD.fullmatch(
        text, core - _SCHEME_WORD_LENGTH, core
    ):
        return None
    if gaps and (gap := _GAP.match(text, core).end()) > core and gap < len(text):
        return gap
    if core < end:
        return None  # the router's reading: this word ends in no scheme word
    if (blanks := _SCHEME_BLANKS.match(text, end)) is None or not _reached(text, blanks.end()):
        return None
    return blanks.end()


#: How many lines a credential's quoted value may take when it is read across record breaks
#: (`_quoted_spans`, issue #1039): the most a quote still open at a record break can cost, when a
#: closing quote stands within it. A key of 8192 bits takes about a hundred lines of PEM, and its
#: armor is a shape of its own (`_armor_spans`), so the value's reach is not what catches the key.
QUOTED_VALUE_LINES = 100

#: A record break, a CR LF counted once: what `QUOTED_VALUE_LINES` counts.
_RECORD_BREAK = re.compile("\r\n|[" + re.escape(_BREAK_CHARS) + "]")

#: The rest of a quoted string, read across record breaks, to its closing quote: in single quotes,
#: the next ``'``; in double quotes, the next ``"`` no backslash escapes.
_QUOTE_REST = {"'": re.compile("[^']*'"), '"': re.compile(r'(?:[^"\\]|\\[\s\S])*"')}


def _quoted_spans(text: str, values: Iterable[int]) -> list[tuple[int, int]]:
    """Every credential's quoted value that spans lines and closes within `QUOTED_VALUE_LINES`
    (issue #1039), in order: from where its value starts (`values`, each credential name's) to the
    end of the word its closing quote is part of.

    The router's reading ends a quote still open at a record break, because such a quote "is prose
    far more often than a value that spans lines" (`_shell_word_end`). After a credential's name the
    value is known to be a credential, so this reading goes on to the closing quote: a private key
    written as ``PRIVATE_KEY="-----BEGIN …"`` over many lines goes whole. **Only when a quote is
    open at the break, and only when it closes**: the value's first word must end at a record break
    with one ``'`` or ``"`` and nothing else still open there, and that quote's first close must
    stand within the cap and not inside a word (`_inside_a_word`). Otherwise nothing is added, and the
    value is the reading's as it always was, so an apostrophe inside a word of later prose
    (``That's``) never costs the lines before it.

    These spans are added to the rules' redactions in a second pass (`_with_spans`), never fed into
    the reading itself, so every value is still read, and every name found, exactly as before. A
    name that stands inside the first word of a value already read is that word's text, and is not
    read again, so the text is read once (``A_TOKEN= (`` many times over would otherwise read every
    open parenthesis to the text's end); each quote's close is looked for within its cap.

    **The word is read without a JSON-escaped piece** (`_escaped_quote_end`, issue #1058): after a
    piece's close the raw ``"`` that closes a JSON string opens a quote, and reading on to its close
    would take the record break and the head of the next record. Read without the piece, a quote
    open at the break is one the value itself opened, as before the piece."""
    spans: list[tuple[int, int]] = []
    scanned = 0  # how far a value's first word has been read: one inside it is that word's text
    for start in sorted(values):
        at = _GAP.match(text, start).end()
        if at >= len(text) or start < scanned or _a_whole_marker(text, at):
            continue
        opened: list[str] = []
        word_end = scanned = _shell_word_end(text, at, opened=opened, pieces=False)[0]
        if len(opened) != 1 or (rest := _QUOTE_REST.get(opened[0])) is None:
            continue
        region = len(text)
        for count, found in enumerate(_RECORD_BREAK.finditer(text, word_end), start=1):
            if count == QUOTED_VALUE_LINES:
                region = found.start()
                break
        close = rest.match(text, word_end, region)
        if close is not None and not _inside_a_word(text, close.end()):
            spans.append((start, _shell_word_end(text, close.end(), pieces=False)[0]))
    return spans


def _inside_a_word(text: str, at: int) -> bool:
    """Whether a closing quote that ends at `at` stands inside a word: a letter, a digit or an
    underscore follows it, as one does an apostrophe in prose (``That's``, ``don't``, ``I'll``,
    ``'90s``), so such a quote never closes a value. Anything else may follow a value's close: a
    blank, a period, a redirect, another quoted piece, which the value's word then takes."""
    return at < len(text) and (text[at].isalnum() or text[at] == "_")


def _run_end(text: str, at: int, stop: int) -> int:
    """Where the canary's run from `at` ends, read no further than `stop`."""
    return _CANARY_RUN.match(text, at, stop).end() if at < stop else stop


def _value_end(
    text: str, start: int, limit: int | None = None, *, gaps: bool = True, pieces: bool = True
) -> int:
    """Where a credential's value from `start` ends: past every word the value reaches, each read
    whole as a shell word, and past the canary's run.

    A value reaches its first word, after any gap it opens with (`_GAP`: whitespace and control
    characters, which the router's reading crosses only as tabs, issue #1035), unless it opens with
    a marker where the canary's run would end after it, which is the whole value. Anything but the
    text's end after the gap opens the value, a ``,`` and a ``}`` included (raw, ``A_TOKEN=<ESC>,K9…``
    is one shell word; flattened, a blank and ``,K9…``); a gap to the text's end opens nothing, and
    the router's reading decides from its first character, so this reading never takes less than
    the router's. The gap goes with the value, as a tab the canary's run crosses always did, so
    ``A_TOKEN= K9…`` and ``A_TOKEN=<NEWLINE>K9…`` are redacted to the same bytes as the line a
    renderer flattened them into. From a word it reaches:

    1. **Across a tab** to the next word, while the word is a lead word (`_LEAD_WORD`): the canary's
       run crosses a tab, so a word after one is still the value's (basecradle-router#502). The next
       word must start where a run could go on (`_reached`).
    2. **Across blanks** to the next word, while the word ends in a bearer scheme word
       (`_SCHEME_WORD`, glued to anything before it, basecradle-router#510), so a doubled scheme
       word goes with the token after both (issue #926), and wherever the value would end just after
       one, a scheme word a tab glues to it included (`_token_after_a_scheme_word`). A scheme word
       with nothing after it on its record is the value alone.
    3. **Into a value of its own** at a credential name's ``=`` outside every quote in the word
       (``x,DB_PASSWORD=<TAB>…``): the redactor's next search starts past that ``=``, so the name's
       value is read here, by this same reading, and goes with this one (the review of #926).

    Each word is read once, the canary's run once from each place the value goes on past it, and the
    walk stops where a word's shell reading runs past its lead word's tab: the value already reaches
    that far. So the value is linear in its length. With `limit`, the result is the router's end or
    `limit`, whichever is less: every scan stops at `limit`, and the reading returns as soon as the
    value reaches it."""
    stop = len(text) if limit is None else min(limit, len(text))
    end = run_end = _run_end(text, start, stop)
    at = start
    while end < stop:  # a value from `at`
        floor = at
        if text.startswith(REDACTED_VALUE, at):
            after = at + len(REDACTED_VALUE)
            if after == len(text) or text[after] in _MARKER_ENDS:
                return min(max(end, after), stop)
        if gaps and (gap := _GAP.match(text, at).end()) > at and gap < len(text):
            at = gap  # a value after the gap (issue #1035)
        elif (tabs := _TABS.match(text, at).end()) > at:  # else the router's reading, exactly
            if not _reached(text, tabs):
                return end  # nothing after the tabs is the value's: a blank, a stop or a break
            at = tabs
        while True:  # the words it reaches
            word_end, at_a_name = _shell_word_end(text, at, stop, pieces=pieces)
            end = max(end, word_end)
            if at_a_name or end >= stop:
                break  # a credential name's `=`: its value is read as one from here
            if (token := _token_after_a_scheme_word(text, at, word_end, gaps)) is not None:
                at = token  # a word after the blanks, on the same record
                if at >= run_end:
                    run_end = _run_end(text, at, stop)
                    end = max(end, run_end)
                continue
            lead = _LEAD_WORD.match(text, at)
            if lead is None or word_end > lead.end() or not _reached(text, lead.end()):
                # No lead word, one the shell reads past, or nothing after its tabs: the value ends,
                # unless it ends just after a scheme word.
                if (token := _token_after_a_scheme_word(text, floor, end, gaps)) is None:
                    return end
                at = floor = token
                if at >= run_end:
                    run_end = _run_end(text, at, stop)
                    end = max(end, run_end)
                continue
            at = lead.end()
        at = word_end
        if at >= run_end:
            run_end = _run_end(text, at, stop)
            end = max(end, run_end)
    return stop


def _credential_spans(
    text: str, limit: int | None = None, *, pieces: bool = True
) -> Iterator[tuple[int, int, int]]:
    """Every credential-named assignment before `limit`: where its name starts, where its value
    starts (the character after the ``=``) and where the value ends (`_value_end`, read no further
    than `limit`), in order of their names; an empty value's two are equal.

    **The names are found as the router finds them** (issue #1035): each search starts where the
    router's reading of the last value ends (``gaps=False``), so every name that reading takes for
    one of its own is read here too, and its value is this reading's, which never ends earlier. A
    value read past a gap can take a name the router reads as its own (``A_TOKEN= "B_TOKEN=x`` up
    to a record break), so the values can overlap; a name standing inside a value this reading has
    already taken has its value read the router's way, which keeps the walk linear."""
    if "=" not in text:
        return
    stop = len(text) if limit is None else min(limit, len(text))
    pos = reach = 0
    while (match := _CREDENTIAL_NAME.search(text, pos, stop)) is not None:
        start = match.end()
        routers = _value_end(text, start, limit, gaps=False, pieces=pieces)
        end = routers if start < reach else _value_end(text, start, limit, pieces=pieces)
        reach = max(reach, end)
        yield match.start(), start, end
        pos = routers


def redact_credentials(text: str) -> str:
    """`text` with every credential-named assignment's value replaced by `REDACTED_VALUE`.

    The name stays. The value (`_value_end`) is every shell word it reaches from the character after
    the ``=`` (`_shell_word_end`), so a quoted value or a ``"$(…)"`` goes whole, and the canary's
    own run, so whatever the canary would read as the value is gone in every record the text is
    written into, a prose line that keeps a tab included. It reaches across a tab after a lead word
    (basecradle-router#502), past a bearer scheme word to its token (issue #926), and into the value
    of a credential name standing in it outside a quote (the review of #926). An empty value (a
    space, a record break or the text's end follows the ``=``) has nothing to hide and is left as it
    is. Linear in `text`, and idempotent: a marker where the canary's run would end after it is a
    whole value. Every value is read twice, with a JSON-escaped piece and without one, and one marker
    is written over every character either reading hides (`_assignments`, issue #1058). The router's
    function of the same name, byte for byte in what it returns (basecradle-router#506), and one of
    the rules `scrub` takes the union of."""
    out: list[str] = []
    pos = 0
    for _, start, end in _assignments(text):
        if end == start:
            continue  # an empty value hides nothing
        if start <= pos:  # a value inside the last one's, or one it touches (`_credential_spans`)
            pos = max(pos, end)
            continue
        out.append(text[pos:start])
        out.append(REDACTED_VALUE)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _assignments(text: str, limit: int | None = None) -> Iterator[tuple[int, int, int]]:
    """Every credential-named assignment `_credential_spans` reads, read twice: with a JSON-escaped
    piece (`_escaped_quote_end`) and without one, the two readings merged in order of their names.

    A piece only ever lengthens a value, but a value it lengthens can take a later name as a quote's
    text (``A_TOKEN=\\"a b\\",'B_TOKEN=' K9…``, whose word now runs to the blank after
    ``'B_TOKEN='``), and that name is then never searched, where the reading without the piece finds
    it and reads its own value on (issue #1058). So every reader of the assignments takes both:
    `redact_credentials` writes one marker over every character either hides, as the router's does
    (basecradle-router#578 at `443aee6`, whose second pass is its reading before the piece),
    `scrub` merges both into its spans, and `bounded` backs a cut off every value either reaches."""
    return heapq.merge(
        _credential_spans(text, limit, pieces=True), _credential_spans(text, limit, pieces=False)
    )


#: One character of the run every **length-gated** redaction rule matches — this module's
#: rules and the box's ``ai_scrub`` alike. A rule with a minimum length (``sk-…{8,}``,
#: ``AIza…{20,}``) cannot redact a credential cut below that minimum, so a cut must never fall inside
#: such a run (`bounded`). On the box, the rules that match a wider charset (bearer, a query value, a
#: heartbeat URL) have no minimum the cut can undercut, so this class is the whole of the rule there.
#: This module's own bearer rule does have one over a wider charset, which is why every log-bound
#: site scrubs **before** it cuts (`scrub`, then `bounded`): no rule here is ever shown a cut text. A
#: new box rule with a minimum length over a wider charset widens this class.
_TOKEN_CHAR = re.compile(r"[A-Za-z0-9_-]")
_TRAILING_RUN = re.compile(r"[A-Za-z0-9_-]+\Z")


def _run_start(text: str, end: int) -> int:
    """Where the ``[A-Za-z0-9_-]`` run that ends at `end` starts (`end` itself when none does),
    read backwards, so backing a cut off a run costs the run's length and no more."""
    start = end
    while start > 0 and _TOKEN_CHAR.match(text, start - 1):
        start -= 1
    return start


def bounded(text: str, cap: int, *, marker: str = "…") -> str:
    """`text` whole if it fits `cap` characters, else a head of it plus `marker` — never cut mid-token.

    **The cut never falls inside a ``[A-Za-z0-9_-]`` run** (issue #787): it backs up to the last
    character outside one, so a token is either whole — and redactable by every rule downstream — or
    absent. Truncating first and redacting later is the order a log pipeline runs in (this module
    scrubs, then cuts; the box's ``ai_scrub`` redacts after both), and a credential cut short of its
    rule's minimum length matches no rule at all and ships as a prefix. A text that is one such run
    past the bound is returned **empty**, which `kv` omits — never half a token. The router's
    ``ai_otel_llm`` remap cuts by the same rule (basecradle-router#385), so the fleet's lines are cut
    the same way whoever writes them.

    The result, marker included, is at most `cap` characters. This is the one cut for any free-text
    value bound for a log line, and such a value is `scrub`-bed first; a site that slices one by hand
    is the defect this exists to retire. Linear in the head it keeps, whatever the text holds
    (issue #929): every position is an index into `text`, and the text is sliced once.
    """
    if len(text) <= cap:
        return text
    cut = max(cap - len(marker), 0)
    if _TOKEN_CHAR.match(text, cut):  # the next character continues the head's last run
        cut = _run_start(text, cut)
    cut, value_end = _whole_values(text, cut)
    head = text[:cut]
    stripped = head.rstrip()
    if stripped != head and value_end == len(stripped):
        stripped += " "  # the blank after a value, so the marker is never glued to it
    return stripped + marker if stripped else ""


#: Each literal rule's label and, after it, everything its value may still take: the rule's own
#: pieces, with the value's run allowed to be empty and its bearer alternative left out (a token run
#: never takes a ``…``, so that alternative ends before a marker glued after it). A head ending inside
#: one of these readings, past its label, ends inside a value the rule would read the marker into
#: (`_whole_values`). The heartbeat URL's label is a space-free run up to its first ``/heartbeat/``,
#: since the box's rule reads any run holding one, and the marker, as the URL's secret.
_OPEN_LABELS = (
    re.compile(f"(?P<label>{_X_API_LABEL}){_X_API_OPENER}{_SCHEME_WORDS}{_X_API_RUN}*"),
    re.compile(f"(?P<label>{_QUERY_LABEL}){_GAP_CHAR}*{_SCHEME_WORDS}{_QUERY_RUN}*"),
    re.compile(f"(?P<label>{_API_KEY_LABEL}){_API_KEY_OPENER}{_SCHEME_WORDS}{_API_KEY_RUN}*"),
    re.compile(r"(?<!\S)(?P<label>\S*?" + re.escape(_HEARTBEAT) + r")\S*"),
)


def _whole_values(text: str, cut: int) -> tuple[int, int | None]:
    """`cut`, an index into `text`, backed off before every value it cuts that a later scrub reads.

    `bounded` treats a value as one token: one whose value the cut reaches goes whole, its name or
    label with it. Otherwise a later scrub (`ScrubbingFormatter` scrubs every line again) reads the
    cut marker or the ``…`` as the value and writes ``[redacted]`` or a whole marker in its place,
    past the bound when the label was short, and always with no ``…`` to say the text was cut. A
    value the cut does not reach is kept. There are two kinds:

    - **A credential-named assignment** (issue #918), reached when the cut halves its
      `REDACTED_VALUE` or its value runs to the cut's very edge, where the ``…`` would be glued to
      it. The assignments are the ones `redact_credentials` reads, found as it finds them, by both
      of its readings (`_assignments`), so a name inside another's value (``A_TOKEN='B_TOKEN=x y
      …``) is that value's text and never stands for it.
    - **A literal rule's label** (issue #931): ``?token=``, ``api_key=``, an ``x-api-key:`` header,
      a heartbeat URL or a credential-named JSON member up to its value's opener (issue #943),
      reached when the head, its trailing blanks gone, ends past the label and inside what its
      value may take (`_OPEN_LABELS`; a member's value to its close, `_members`): ``?token= tail``
      cut to ``?token=…`` scrubs to ``[redacted]``, ten characters for a cap of nine. A blank
      between the label and the marker would keep the label for some rules and not for others (an
      ``x-api-key:`` value and a scheme word's token are read across blanks), so a reached label
      goes whole, as a name does.

    Every reading goes no further than the first cut, and each search goes on from where the last
    reading ended, so each rule reads the head once, as `scrub` reads the text (issue #929: backing
    off by re-slicing the text and re-searching it, once per name, was quadratic). The cut then
    walks back over what was found, latest first, each item checked against the cut as it stands
    then; an item past the cut is already gone. A marker that opens with a blank reads less than
    these readings assume, so it can cost text that could have stayed (a label, with any token run
    glued before it), never keep a label that should go. Returns the cut and where the farthest value
    of the assignments it keeps ends (the two readings' values can overlap, so the latest name's is
    not always the farthest), or ``None`` when it keeps none."""
    found: list[tuple[int, int, int]] = []  # an assignment's name start, -1 and its value end
    for name_start, start, end in _assignments(text, cut):
        if end == start < cut and _GAP.match(text, start, cut).end() >= cut:
            end = cut  # nothing but a gap to the cut: a later scrub reads the `…` as the value
        found.append((name_start, -1, end))
        if end >= cut:
            break  # this value reaches the cut, so any name after it goes with this one
    labels = (
        ((m.start(), m.end("label"), m.end()) for m in rule.finditer(text, 0, cut))
        for rule in _OPEN_LABELS
    )  # each label's start, its end, and where the reading after it ends
    items = list(heapq.merge(found, *labels, _members(text, cut)))
    end = _head_end(text, cut)
    kept: int | None = None
    for start, label_end, reach in reversed(items):
        if start >= cut:
            continue  # cut away with a value after it
        if label_end < 0:
            if reach < cut:  # an assignment the cut does not reach: the farthest sets the blank
                kept = reach if kept is None else max(kept, reach)
                continue
        elif not label_end <= end <= reach:
            continue  # a label the head does not end in the value of
        cut = _run_start(text, start)
        end = _head_end(text, cut)
        kept = None
    return cut, kept


def _head_end(text: str, cut: int) -> int:
    """Where the head ``text[:cut]`` ends once `str.rstrip` has taken its trailing blanks, read
    backwards, so it costs the blanks and no more."""
    while cut > 0 and text[cut - 1].isspace():
        cut -= 1
    return cut


def scrub(text: str) -> str:
    """`text` with every secret the definition knows redacted: `scrub_counted`'s text."""
    return scrub_counted(text)[0]


def scrub_counted(text: str) -> tuple[str, int]:
    """`text` with every secret the definition knows redacted, and how many redactions it wrote.

    Six rules, each reading `text` as it came: the agent's own configured secrets by value
    (`_value_spans`, issue #999), the heartbeat URL (`_HEARTBEAT_RUN`), the literal
    rules (`_X_API_KEY`, `_QUERY`, `_API_KEY`, a credential-named JSON member's string value
    (`_MEMBER`), `_BEARER`), the value of every credential-named assignment (`_assignments`,
    which `redact_credentials` renders alone), and the prefix rules
    (`_PREFIXED`). Two readings are then added over them (`_added`, issue #1039): a private key's
    armor (`_armor_spans`), and a credential's quoted value read across lines to its close
    (`_quoted_spans`); merged in a second pass (`_with_spans`), they only ever add to what the
    rules took. **What the scrub takes is the union of what the rules take** (issue #929): the
    spans they match are merged where they overlap or touch, and each merged span is written once —
    as `REDACTED_VALUE` when it starts where a credential name's value starts, the name kept, and
    as ``[redacted]`` otherwise. A prefixed match `_is_word` reads as a word is no span.

    The union is why no rule can take less beside another than alone, which passes run one after
    another could not promise: a pass shown an earlier pass's ``[redacted]`` reads a different text,
    and every leak of that kind is recorded at `_X_API_KEY`. So ``scrub`` redacts everything
    `redact_credentials` redacts, and everything each other rule redacts on its own. A literal label
    ending at the ``=`` of a name the assignment rule found keeps it (``OPENAI_API_KEY=…``,
    ``?ACCESS_TOKEN=…``, ``X-API-KEY=…``), its value then one with the assignment's.

    **The marker reads back as itself**: a second scrub of the text `scrub` returned leaves an
    assignment's `REDACTED_VALUE` as it is, when that text has no record break, which is every text
    a harness record holds (`_flatten`, `_one_line`). It is read as a shell word, so it can grow on a
    second scrub only from what was put after it since, and then only toward redaction: a quote
    left open at a raw break, or the closing quote a ``!r`` rendering glues on (``"…X_TOKEN='<a
    redacted value>'" to Vertex`` loses `` to Vertex``). (A literal rule can still read its own
    ``[redacted]`` as a value, ``?token=&key=…``, as it could before #918.)

    Run on a whole text **before** `bounded` cuts it, so a rule is never shown a credential cut
    short of its own minimum. `kv` does both itself; a site that cuts a text for a log line before
    `kv` sees it calls this first. Linear in `text`: each rule reads it once, and the spans, each
    rule's already in order, are merged in one pass.
    """
    values, spans = _spans(text)
    redactions = _with_spans(text, values, _redactions(text, values, spans), _added(text, values))
    out: list[str] = []
    pos = count = 0
    for start, end, marker in redactions:
        out += [text[pos:start], marker]
        count += text[start:end] != marker  # a marker already there is no new redaction
        pos = end
    out.append(text[pos:])
    return "".join(out), count


def scrub_parts(parts: Sequence[str]) -> list[str]:
    """`parts`, one text written in pieces, redacted as that one text: `scrub_parts_counted`'s."""
    return scrub_parts_counted(parts)[0]


def scrub_parts_counted(parts: Sequence[str]) -> tuple[list[str], list[int]]:
    """Each of `parts` as its share of one redaction of them all, and how many redactions each holds.

    **A text the harness holds in pieces is still one text** (issue #1020). A reply cut off at its
    output budget and the resume that finished it are one reply in two messages, and a secret the
    cut fell inside is in neither: its opening may match a shape and be blanked, while the rest opens
    the continuation, where nothing recognizes it, and is written as it stands. So the pieces are
    redacted together: the rules read ``"".join(parts)``, and what each piece keeps is what that
    redaction leaves of it. A redaction is written once, in the **last** piece it took something
    from, and what it took from the pieces before is gone from them. ``"".join`` of the result is
    therefore the joined text redacted, and no piece keeps any part of a secret the joined text holds
    whole. The last piece, never the first, and when the redaction ends exactly where that piece
    ends, the start of the next piece that holds anything: a piece saved with a marker at its end
    reads, on the next save, as a cut a redaction already reached (below), so a marker the joint
    reading wrote there would take the next piece's opening words when the transcript is read back.
    Written after the cut, it reads back as itself. Only the reply's last piece can end in one.

    **Each piece's own reading is taken too.** Joining can make a rule decline what it takes in a
    piece (a key glued to the last word of the piece before reads as a word, `_is_word`), so every
    piece's own spans are added, read where they stand in the joined text: the union `scrub` keeps
    among its rules, kept across the pieces. One corner stays where `scrub` itself has it: a
    credential value read on through a marker (`_past_marker`) can end differently in the joined text
    than in the piece, and the joined reading decides. One piece is `scrub_counted` exactly.

    **A piece that ends in a redaction marker is a cut the redaction already reached**
    (`_through_the_cut`): a fragment saved before its resume existed was redacted alone, so a key it
    ended inside is ``[redacted]`` there, and nothing of the key is left to recognize the rest by. So
    the run of key and URL characters that opens the next piece (`_KEY_RUN`) goes with that marker,
    added to the redactions the rules made and never changing one of them. It errs toward
    redaction, and is bounded to that one run: what the model glued onto a marker that ended a key
    exactly at the cut goes too, once (the marker then stands after the cut and reads back as
    itself), and a quote, a bracket, a comma, a blank or a letter outside ASCII is never taken.

    A redaction is counted in every piece it took something from, so a secret across a cut counts
    once in each piece it was split across.
    """
    whole = "".join(parts)
    values, spans = _spans(whole)
    added = _added(whole, values)
    if len(parts) > 1:
        streams = [spans]
        offset = 0
        for part in parts:
            own_values, own = _spans(part)
            values |= {offset + start for start in own_values}
            streams.append(_shifted(own, offset))
            added.extend(_shifted(_added(part, own_values), offset))
            offset += len(part)
        spans = heapq.merge(*streams)
    redactions: Iterable[tuple[int, int, str]] = _with_spans(
        whole, values, _redactions(whole, values, spans), added
    )
    if len(parts) > 1:
        redactions = _with_runs(list(redactions), _through_the_cut(parts, whole))
    starts = [0]
    for part in parts[:-1]:
        starts.append(starts[-1] + len(part))
    shares: list[list[str]] = [[] for _ in parts]
    counts = [0] * len(parts)

    def touched(begin: int, end: int) -> Iterator[int]:
        """Each piece holding some of ``whole[begin:end]``; an empty piece holds nothing."""
        return (
            k
            for k, first in enumerate(starts)
            if parts[k] and first < end and begin < first + len(parts[k])
        )

    def keep(begin: int, end: int) -> None:
        for k in touched(begin, end):
            shares[k].append(whole[max(begin, starts[k]) : min(end, starts[k] + len(parts[k]))])

    pos = 0
    for start, end, marker in redactions:
        keep(pos, start)
        pieces = list(touched(start, end))
        target = pieces[-1]  # the last piece it took from (see above)…
        if end == starts[target] + len(parts[target]):  # …or, ending at that piece's end, the next
            target = next((k for k in range(target + 1, len(parts)) if parts[k]), target)
        shares[target].append(marker)
        if whole[start:end] != marker:  # a marker already there is no new redaction
            for k in pieces:
                counts[k] += 1
        pos = end
    keep(pos, len(whole))
    return ["".join(share) for share in shares], counts


def _spans(text: str) -> tuple[set[int], Iterator[tuple[int, int]]]:
    """Every rule's spans of `text`, in order, and where each credential name's value starts in it,
    empty values included: what `_redactions` merges (`scrub_counted`). The assignments are read
    both ways `redact_credentials` reads them (`_assignments`)."""
    values: set[int] = set()
    assignments: list[tuple[int, int]] = []
    for _, start, end in _assignments(text):
        values.add(start)
        if end > start:
            assignments.append((start, end))
    spans = heapq.merge(
        _value_spans(text),
        assignments,
        (_heartbeat_span(match) for match in _HEARTBEAT_RUN.finditer(text)),
        _literal_spans(_X_API_KEY, text, values),
        _literal_spans(_QUERY, text, values),
        _literal_spans(_API_KEY, text, values),
        _whole_value_spans(_QUOTED_X_API_KEY, text, values),
        _whole_value_spans(_QUOTED_API_KEY, text, values),
        _whole_value_spans(_EXPANDED_API_KEY, text, values),
        _member_spans(text),
        _bearer_spans(text),
        (match.span() for match in _PREFIX_RULES.finditer(text) if not _is_word(match)),
    )
    return values, spans


#: What `_through_the_cut` takes after a marker that ends a piece: the characters of a key, a token
#: and a URL, ASCII only, and nothing that closes a quoted value, a list or a sentence's clause.
_KEY_RUN = re.compile(r"[A-Za-z0-9._~+/=%&?:@-]+")


def _through_the_cut(parts: Sequence[str], whole: str) -> list[tuple[int, int]]:
    """A span from each `REDACTED` a piece ends in through the `_KEY_RUN` that opens the text after
    it (`scrub_parts_counted`), in order."""
    spans: list[tuple[int, int]] = []
    end = 0
    for part in parts:
        end += len(part)
        if part.endswith(REDACTED) and (run := _KEY_RUN.match(whole, end)) is not None:
            spans.append((end - len(REDACTED), run.end()))
    return spans


def _with_runs(
    redactions: list[tuple[int, int, str]], runs: list[tuple[int, int]]
) -> list[tuple[int, int, str]]:
    """``redactions`` with each of ``runs`` added: a redaction a run overlaps or touches grows to
    cover it, keeping its own marker (`REDACTED_VALUE` if any it joins had one), and a run that
    meets none is written as `REDACTED`. Added after the rules' merge, never fed into it, so a run
    can only add to what the rules took (`_past_marker` is not monotone in a span's end)."""
    merged: list[tuple[int, int, str]] = []
    for start, end, marker in sorted([*redactions, *((s, e, REDACTED) for s, e in runs)]):
        if merged and start <= merged[-1][1]:
            first, last, kept = merged[-1]
            value = REDACTED_VALUE if REDACTED_VALUE in (kept, marker) else REDACTED
            merged[-1] = (first, max(last, end), value)
        else:
            merged.append((start, end, marker))
    return merged


def _added(text: str, values: set[int]) -> list[tuple[int, int]]:
    """The spans the second pass adds to the rules' redactions of `text` (`_with_spans`)."""
    return [*_armor_spans(text), *_quoted_spans(text, values)]


def _a_whole_marker(text: str, at: int) -> bool:
    """Whether a value opens at `at` with `REDACTED_VALUE` where a reading stops after it: the whole
    value, as `_value_end` reads it, so a marker the scrub wrote reads back as itself."""
    after = at + len(REDACTED_VALUE)
    return text.startswith(REDACTED_VALUE, at) and (
        after == len(text) or text[after] in _MARKER_ENDS
    )


def _with_spans(
    text: str,
    values: set[int],
    redactions: Iterable[tuple[int, int, str]],
    spans: Iterable[tuple[int, int]],
) -> list[tuple[int, int, str]]:
    """The rules' `redactions` with `spans` added in a second pass (issue #1039): a private key's
    armor (`_armor_spans`) and a credential's quoted value read across lines (`_quoted_spans`).

    Added after the rules' merge, never fed into it, because `_past_marker` is not monotone in a
    span's end (`_with_runs`): an armor can start before a credential's name whose value it holds,
    and merged with the rules it would write that value as ``[redacted]`` and lose what a second
    reading of its marker took, a token after it included. So the redactions the rules made are
    merged again with these spans, by `_redactions` itself: every one of them is held whole, a span
    that starts where a credential's value starts is written as `REDACTED_VALUE` and takes what a
    second reading of it would take, and nothing the rules redacted is ever kept."""
    added = sorted(spans)
    if not added:
        return list(redactions)  # the rules' redactions, exactly
    made = ((start, end) for start, end, _ in redactions)
    return list(_redactions(text, values, heapq.merge(made, added)))


def _shifted(spans: Iterable[tuple[int, int]], offset: int) -> Iterator[tuple[int, int]]:
    """`spans` of a piece, read where the piece stands in the text it is part of."""
    return ((start + offset, end + offset) for start, end in spans)


def _redactions(
    text: str, values: set[int], spans: Iterator[tuple[int, int]]
) -> Iterator[tuple[int, int, str]]:
    """Each redaction `scrub` writes in `text`, in order: where it starts, where it ends, its marker.

    The spans are merged where they overlap or touch, and a span that starts where a credential
    name's value starts (`values`) is written as `REDACTED_VALUE`, taking what a second reading of
    that marker would take (`_past_marker`); every other span is written as `REDACTED`."""
    pending = next(spans, None)
    while pending is not None:
        start, end = pending
        marked = start in values
        pending = next(spans, None)
        while True:
            while pending is not None and pending[0] <= end:
                end = max(end, pending[1])
                pending = next(spans, None)
            if not marked or (grown := _past_marker(text, end)) == end:
                break
            end = grown  # what a second reading of the marker would take, and the spans it meets
        yield start, end, REDACTED_VALUE if marked else REDACTED


def _past_marker(text: str, at: int) -> int:
    """Where a value ends once `scrub` has written its marker for `text` up to `at`: `at` itself when
    a marker ends a value there (`_MARKER_ENDS`), else as far as reading the marker again would go.

    A span another rule ends can end where a value would not (``OPENAI_API_KEY=x-api-key:
    `$'sk-)``: the header's value stops at the ``'``), and a marker written there is read again
    with what follows it as one shell word. So the span takes what that reading takes: the rest of
    the word the marker begins, then the value of a credential name it ends at, or the token after
    the scheme word it ends in, each read as `_value_end` reads one. A value `_value_end` reads
    ends where a marker ends one, so a marker `scrub` writes reads back as itself."""
    if at == len(text) or text[at] in _MARKER_ENDS:
        return at
    word_end, at_a_name = _shell_word_end(text, at)
    if at_a_name:
        return _value_end(text, word_end)
    token = _token_after_a_scheme_word(text, at, word_end)
    return word_end if token is None else max(word_end, _value_end(text, token))


# --- a quoted or expanded value, read whole (issue #1055, basecradle-router#564) -------------------
#
# The ``x-api-key`` header's and the ``api_key=`` assignment's own readings stop their value at its
# first blank, so a value its label opened with a quote and that holds a blank (``x-api-key:
# "K9abc K9def"``), or one that opens with a ``${…}`` holding one (``api_key=${DEFAULT K9…}``),
# shipped its tail: ``[redacted] K9def"``. A header's or an assignment's value is taken whole, so
# two readings stand **beside** each rule's own, never in its place, and the union takes what any
# takes (`scrub`). They are the servers' readings (basecradle-router#564, its `QUOTED_VALUE` and
# `API_KEY_EXPANSION`), matched alike, so the harness's reading ends no earlier than theirs:
#
# - **A value its label opened with a quote goes to that quote's close**, blanks included, and the
#   close is left out of the span, so a JSON string the value stands in keeps its quote. A ``"`` reads
#   JSON's escapes (a backslash takes the next character); a ``'`` and an escaped quote never cross a
#   bare ``"``, the line's own, and a backslash in them only escapes something that is no quote. An
#   escaped quote closes only at its own depth, a quote after exactly the opener's run of
#   backslashes, ``2**d - 1`` at depth ``d`` (`_QUOTE_DEPTHS`, as the servers read), a quote after a
#   longer run being the value's. **A close stands at a word's end**: a blank or tab, a ``,``, ``}``,
#   ``)``, ``]`` or ``;``, a record break or the text's end after it, and after any close but a raw
#   ``"``'s also a ``"`` or a backslash, a JSON string's end (``{"m":"api_key='K9a K9b'"}``,
#   ``Client(api_key='K9a K9b')``). So a quote that ends a logfmt value never opens one that takes
#   the next field (``msg="set api_key=" next=1``, which the assignment rule's own reading still
#   reads as it did), and a quote that never closes there opens nothing: its value is the rule's
#   own reading, as before.
# - **An ``api_key=`` value that opens with a closed ``${…}`` goes whole**: the expansion, blanks
#   inside it included, then the rest of the value's run, as a credential's value reads one (the
#   router's `_EXPANSION`, whose text never holds a brace, a ``"`` or a record break).
#
# The span is the rule's own: the label goes with the value as ``[redacted]``, but a label that
# ends in a credential's name keeps it (``API_KEY='…'``), its value then one with the assignment's.
# The header's name is the header rule's own (`_X_API_LABEL`), which reads its quote after any run
# of backslashes, as the servers' does. **Where the harness differs, it takes more**: a marker
# already standing in a quoted value is read as a value, where the servers keep it (the marker the
# harness writes after a credential's name reads back as itself through the assignment rule). As
# with every rule here, a second scrub can take more, never less: a value redacted inside a quoted
# one can leave that quote closing at a word's end, so its reading takes the rest. Each
# reading is linear: no value crosses a bare ``"``, a ``'``'s crosses no quote at all, an escaped
# quote's crosses no quote of its own kind but one escaped deeper than its own (an escaped ``'``'s
# no ``"`` at all), and an expansion crosses no ``{``, ``}`` or ``"``. Each opener therefore stops the reading of the last one of its
# kind and depth, and no place is crossed by more than one reading per kind of opener.
_QUOTE_STOPS = re.escape(_BREAK_CHARS)
_QUOTE_ENDS = re.escape(_WORD_ENDS)
#: What follows a raw ``"``'s close, and what follows any other close (`_ESCAPED_CLOSE_ENDS`). An
#: escaped quote is read at each of `_QUOTE_DEPTHS`.
_RAW_CLOSE_END = rf"(?:[{_QUOTE_ENDS}]|\Z)"
_CLOSE_END = rf'(?:[{_QUOTE_ENDS}"\\]|\Z)'


def _escaped_quoted(quote: str, name: str, depth: int) -> str:
    """A value an escaped `quote` opens at `depth`, to its close, captured as `name` + `depth`."""
    run = 2**depth - 1
    keep = f'[^"\\\\{_QUOTE_STOPS}]' if quote == '"' else f'[^{quote}"\\\\{_QUOTE_STOPS}]'
    return (
        rf"\\{{{run}}}{quote}(?:{keep}|\\+{keep}|\\{{{run + 1},}}{quote})*"
        rf"(?P<{name}{depth}>\\{{{run}}}{quote}{_CLOSE_END})"
    )


_QUOTED_VALUE = (
    rf'(?:"(?:[^"\\{_QUOTE_STOPS}]|\\[^{_QUOTE_STOPS}])*(?P<close_dq>"{_RAW_CLOSE_END})'
    rf"|'(?:[^'\"\\{_QUOTE_STOPS}]|\\+[^'\"\\{_QUOTE_STOPS}])*(?P<close_sq>'{_CLOSE_END})"
    + "".join("|" + _escaped_quoted('"', "close_edq", d) for d in _QUOTE_DEPTHS)
    + "".join("|" + _escaped_quoted("'", "close_esq", d) for d in _QUOTE_DEPTHS)
    + ")"
)
#: The groups a quoted value's close is captured in, one per opener; one of them matched.
_QUOTE_CLOSES = (
    "close_dq",
    "close_sq",
    *(f"close_edq{d}" for d in _QUOTE_DEPTHS),
    *(f"close_esq{d}" for d in _QUOTE_DEPTHS),
)
_QUOTED_X_API_KEY = re.compile(f"{_X_API_LABEL}{_GAP_CHAR}*b?{_QUOTED_VALUE}")
_QUOTED_API_KEY = re.compile(f"(?P<label>{_API_KEY_LABEL}){_GAP_CHAR}*{_QUOTED_VALUE}")
_EXPANSION = rf"\$\{{(?:[^{{}}\"\\{_QUOTE_STOPS}]|\\[^{_QUOTE_STOPS}])*\}}"
_EXPANDED_API_KEY = re.compile(
    rf'(?P<label>{_API_KEY_LABEL}){_GAP_CHAR}*(?P<value>(?:\\*")?{_EXPANSION}{_API_KEY_RUN}*)'
)


def _whole_value_spans(
    rule: re.Pattern[str], text: str, values: set[int]
) -> Iterator[tuple[int, int]]:
    """Every value `rule`, a reading beside a literal rule's own, takes whole: from the label (or,
    when a credential's value starts after it, the label's end) to the quoted value's close, or to
    the expansion's run's end before the backslashes that escape the quote it stops at
    (`_literal_end`). In order, each search starting where the last match ended, as the servers
    read (each match is a value, so no label inside one stands for another)."""
    labelled = "label" in rule.groupindex
    for match in rule.finditer(text):
        if "value" in rule.groupindex:
            end = _literal_end(match)
        else:
            end = next(match.start(g) for g in _QUOTE_CLOSES if match.start(g) >= 0)
        label_end = match.end("label") if labelled else -1
        yield (label_end if label_end in values else match.start()), end


def _literal_spans(rule: re.Pattern[str], text: str, values: set[int]) -> Iterator[tuple[int, int]]:
    """Every match of a literal rule, read on through a label its value ends in, its label left out
    when a credential's value starts after it (`scrub`).

    A value can end in the next value's own label (``api_key=x,api_key="eyJ…"``, whose value is
    ``x,api_key=`` up to the quote; ``x-api-key: "x-api-key": "K9…"``, ``x-api-key: x-api-key:Bearer
    K9…``), and the value after it would then be matched by nothing, since each search starts past
    the last match (the review of #929, issue #934). So while a match whose label stands in the
    value reaches further, it is read too, and the span ends where the last one does. Only two
    places hold such a label, because a label anywhere else is followed by the run the value
    already read, which stops where the value stops, and is left the same odd run of backslashes
    before that stop (`_literal_end`, whatever either opened with: issue #937):

    - **Where the value stops**: the label ends there, before the backslashes that escape the stop
      (``api_key=x,api_key=\\"eyJ…``), or before the one scheme word its value may open with
      (``api_key=x,api_key=Bearer abc``).
    - **Just before the value's glued scheme word**, when the value ended in one and its token
      (``api_key=\\"api_key=bearer<TAB>X-API-KEY=``): that label reads the scheme word as its own
      and then its run, which is wider than a token and goes on past it.

    A label's value may open with a gap (`_GAP`, issue #1035), and a control character is also a
    character of the value's run, so a label in the value can stand before a gap of any length the
    value took. Each place is therefore taken before the backslashes **and** the gap characters
    that end the value there, and `_LITERAL_REACH` is searched before that. **A gap inside the
    label costs no reach** (`_reach_back`, issue #1057): a header's label may hold one of any length
    between its name and its separator, and between its separator and its value's ``b``
    (``x-api-key<gap>:``, ``x-api-key:<gap>b``), and a fixed count of characters back left such a
    label's name outside the search, so the value after it went to no rule.

    So only `_LITERAL_REACH` characters before each, gap characters not counted, are searched, and
    the rule stays linear. In order, since each span starts no earlier than the one before it ends."""
    reach, labelled = _LITERAL_REACH[rule], "label" in rule.groupindex
    pos = 0
    while (match := _literal_search(rule, text, pos)) is not None:
        last, end = match, _literal_end(match)
        while True:
            floor = last.start("value")
            stop = _before_escapes_and_gaps(text, end, floor)
            places: list[Iterable[int]] = [range(_reach_back(text, stop, floor, reach), end)]
            if (glued := last.start("glued")) >= 0:
                start = _before_escapes_and_gaps(text, glued, floor)
                places.append(range(_reach_back(text, start, floor, reach), glued))
            inner = next(
                (
                    m
                    for place in places
                    for i in place
                    if (m := rule.match(text, i))
                    and not _closes(m)
                    and not _a_marker(m)
                    and _literal_end(m) > end
                ),
                None,
            )
            if inner is None:
                # A scheme word the value ends in takes the run after its gap, and a label that run
                # holds is read on in turn.
                if (grown := _past_scheme_gaps(text, floor, end, _LITERAL_RUNS[rule])) == end:
                    break
                end = grown
                continue
            last, end = inner, _literal_end(inner)
        label_end = match.end("label") if labelled else -1
        yield (label_end if label_end in values else match.start()), end
        pos = end


def _reach_back(text: str, at: int, floor: int, reach: int) -> int:
    """Where a label that ends at `at` may start, at the earliest: `reach` characters back, a gap
    character (`_GAP_CHAR`) not counted, since a label may hold a gap of any length, and no further
    back than `floor` (`_literal_spans`)."""
    while at > floor and reach > 0:
        at -= 1
        if not _ONE_GAP_CHAR.match(text, at):
            reach -= 1
    return at


def _before_escapes_and_gaps(text: str, at: int, floor: int, *, escapes: bool = True) -> int:
    """Where the run of gap characters (`_GAP_CHAR`), and of backslashes unless `escapes` is false,
    that ends at `at` starts, read backwards no further than `floor`."""
    while at > floor and ((escapes and text[at - 1] == "\\") or _ONE_GAP_CHAR.match(text, at - 1)):
        at -= 1
    return at


def _past_scheme_gaps(text: str, floor: int, end: int, run: re.Pattern[str]) -> int:
    """Where a literal rule's value from `floor` ends once each scheme word it ends in has the run
    after its gap (issue #1035): flattened, ``api_key=Kbearer<ESC>,K9…`` is ``api_key=Kbearer ,K9…``,
    whose value would end at the scheme word, where the raw text's run took ``,K9…`` too. Each
    step reads new text, so the walk is linear. A control character the run took after the scheme
    word is part of its gap (``api_key=Kbearer<ESC><TAB>,K9…``), so the word is looked for before
    the gap characters the run ends in."""
    while True:
        core = _before_escapes_and_gaps(text, end, floor, escapes=False)
        if core - floor < _SCHEME_WORD_LENGTH or not _SCHEME_WORD.fullmatch(
            text, core - _SCHEME_WORD_LENGTH, core
        ):
            return end
        gap = _GAP.match(text, core).end()
        if gap <= end or (after := run.match(text, gap).end()) == gap:
            return end
        end = after


def _literal_search(rule: re.Pattern[str], text: str, pos: int) -> re.Match[str] | None:
    """The first match of a literal rule from `pos` whose opener opens a value (`_closes`)."""
    while (match := rule.search(text, pos)) is not None and (_closes(match) or _a_marker(match)):
        pos = match.end("opener") if _closes(match) else match.end()
    return match


def _a_marker(match: re.Match[str]) -> bool:
    """Whether a literal rule's `match` read a value that is a `REDACTED` a gap stands before
    (issue #1035): ``api_key= [redacted]`` is what `scrub` wrote for ``api_key= &key=K9…``, and
    reading the marker as the label's value would make a second scrub change the text."""
    at = match.start("value")
    return (
        match.group("value") == REDACTED
        and at > 0
        and bool(_ONE_GAP_CHAR.match(match.string, at - 1))
    )


def _closes(match: re.Match[str]) -> bool:
    """Whether a literal rule's `match` opened its value at the close of the string it sits in.

    So it did when the opener is a ``"``, escaped or not, and the value it opens is JSON's structure
    and nothing else (`_STRUCTURE`) before any backslashes that escape the quote it stops at:
    ``{"h":"api_key=","k":"v"}``, whose ``"`` after the label is the string's own close and whose
    value is the ``,`` after it (issue #939). A close is followed by structure, and no key is a run
    of it, so the quote opens nothing, and the match is no value. A ``'`` closes no JSON string, so
    an opener that is one still opens. A value of backslashes alone follows a real opener
    (``api_key=\\"\\\\"``, a quote and an escaped backslash), since structure, never a backslash,
    follows a close. The query rule's value has no opener (issue #939 left it as it was), so this
    never judges it."""
    opener = match.groupdict().get("opener") or ""
    # Its quote, not its gap: walked back once, since a pattern anchored at the end (``gap+\Z``)
    # retries from every gap character and is quadratic in a long gap.
    opener = opener[: _before_escapes_and_gaps(opener, len(opener), 0, escapes=False)]
    if not opener or opener[-1] != '"':
        return False
    value = match.group("value").rstrip("\\")
    return bool(value) and set(value) <= _STRUCTURE


def _literal_end(match: re.Match[str]) -> int:
    """Where a literal rule's `match` ends as a span: its end, but before the odd run of backslashes
    that escapes the quote its value stops at, whatever the value opened with (issues #934, #937).

    After an odd run the quote is escaped, and the run is left whole: how much of it is the quote's
    escape and how much the value's own escaped backslashes depends on how deeply the quote is
    nested, which no reading of the run can tell, and every JSON string the line held parses as it
    did only while the run stays. So the key goes and no string it was nested in loses its close to
    the run, the line's own or one inside it (``{"h":"api_key=\\"K9…\\""}`` scrubs to
    ``{"h":"[redacted]\\""}``, and ``{"log": "{\\"h\\":\\"api_key=x\\\\\\\\\\"}"}`` to
    ``{"log": "{\\"h\\":\\"[redacted]\\\\\\\\\\"}"}``). After an even run the quote is a real one, the
    backslashes escaping each other, and they go with the value. A backslash is never a key's. (An
    inner string's real close after an even run, none included, reaches the line as an odd run and
    is read as an escaped opener, which opens nothing where structure and the next string follow it
    (`_closes`), and loses its close before any other value.)"""
    end, text = match.end(), match.string
    if text[end : end + 1] != '"':
        return end
    run = end
    while run > match.start("value") and text[run - 1] == "\\":
        run -= 1
    return run if (end - run) % 2 else end


def _bearer_spans(text: str) -> Iterator[tuple[int, int]]:
    """Every bearer header's span: its scheme word, any scheme words after it, and its token
    (`_bearer_end`). Matches are read leftmost-first, as the box's regular expression reads them:
    one that starts inside a span already walked is not walked again, so a scheme word inside a
    walked token (``Bearer 'a Bearer "eyJ' x"``) is that token's text, and the rule stays linear."""
    reach = -1
    for match in _BEARER.finditer(text):
        end = _bearer_end(text, match) if match.start() >= reach else match.end()
        reach = max(reach, end)
        yield match.start(), end


def _bearer_end(text: str, match: re.Match[str]) -> int:
    """Where a bearer header `match` found ends, once a run of scheme words has its token.

    The token a quote or a substitution opens is the shell word it opens (`_shell_word_end`). While
    the word the token is part of ends in the scheme word, in any case, as the rule's own scheme
    word may be glued to anything (``Bearer x.Bearer 'eyJ…'``, ``Bearer a=Bearer eyJ…``,
    ``Bearer "q"bearer 'eyJ…'``), the word after the whitespace that follows it is a token too,
    read the same way; the last token read is where the header ends (issue #929). A scheme word with
    no token after it ends nothing. Each word is read once, so the walk is linear in its length."""
    end, at = match.end(), match.end("scheme")
    while True:
        if (escaped := _ESCAPED_TOKEN.match(text, at)) is not None:
            word = escaped.end()
            end = max(end, word)
        elif text.startswith(_TOKEN_OPENERS, at):
            word = _shell_word_end(text, at)[0]
            end = max(end, word)
        else:
            if (token := _BEARER_TOKEN.match(text, at)) is not None:
                end = max(end, token.end())
            word = _GLUE_RUN.match(text, at).end()
        if (
            word - at < _SCHEME_WORD_LENGTH
            or text[word - _SCHEME_WORD_LENGTH : word].lower() != _SCHEME_LETTERS
        ):
            return end
        if (gap := _BEARER_GAP.match(text, word)) is None:
            return end
        at = gap.end()


def _heartbeat_span(match: re.Match[str]) -> tuple[int, int]:
    """The span of a space-free run holding a heartbeat URL that the box's rule would redact."""
    run = match.group()
    start = run.index(_HEARTBEAT)
    scheme = _URL_SCHEME.search(run, 0, run.rindex(_HEARTBEAT, 0, len(run) - 1))
    if scheme:
        start = min(start, scheme.start())
    bearer = _TRAILING_BEARER.search(run, start)
    return match.start() + start, match.end() - (len(bearer.group()) if bearer else 0)


def _heartbeat(match: re.Match[str]) -> str:
    """A space-free run holding a heartbeat URL, redacted from where the box's rule would begin."""
    start, end = _heartbeat_span(match)
    text = match.string
    return text[match.start() : start] + REDACTED + text[end : match.end()]


def _is_word(match: re.Match[str]) -> bool:
    """Whether a prefixed match is part of a word rather than a credential (issue #794).

    Glued to a letter, digit or combining mark (any script), **and** its run after the prefix holds
    no digit and no uppercase letter — never one without the other, because a serialization can glue
    a key to a letter, and a key's run always holds a digit or a capital with overwhelming
    certainty. A glued word whose run holds one is still redacted: the scrub errs toward redaction.
    Only the prefix rules ask; every other rule redacts unconditionally.

    **A match that took a glued key is never a word** (issue #858): its glued tail can hold a later
    key that was no part of any word (``xhf_…ghp_…-sk-…``, whose ``sk-`` follows a ``-``), and judged
    as one run, all lowercase, it would be kept. No word holds a whole key by a rule's own shape.
    """
    if any(name.startswith("glued") for name, value in match.groupdict().items() if value):
        return False
    if match.start() == 0:
        return False
    if unicodedata.category(match.string[match.start() - 1])[0] not in "LNM":
        return False
    run = match.group()[_PREFIX.match(match.group()).end() :]
    return not any(c.isdigit() or c.isupper() for c in run)


# --- by value: the agent's own configured secrets (issue #999) -----------------------------------

_CONFIGURED = _section("configured_values")

#: The shortest configured value a bare match blanks. `@briggs`'s rule for memory (issue #999,
#: recorded by the capital 2026-11-23), and the floor the vendor-key rules use: a shorter bare match
#: would take ordinary words out of a memory that does not forget. A shorter value is still blanked
#: where a credential name introduces it, by the assignment rule.
CONFIGURED_VALUE_FLOOR = _CONFIGURED["minimum_length"]

#: A whole name that names a credential, by the assignment rule's own words and tail: the test the
#: environment's names and a held credential's name are put to. The same words as `CREDENTIAL_NAME`,
#: never a second list, and anchored at both ends because here the name is all there is.
_WHOLE_CREDENTIAL_NAME = re.compile("[A-Z0-9_]*" + _WORD_AND_TAIL)


def names_a_credential(name: str) -> bool:
    """Whether `name` (an environment variable's, an MCP server's ``env`` key or header) names a
    credential: upper-cased with ``-`` read as ``_``, it is capitals, digits and ``_`` ending in one
    of the assignment rule's words and, optionally, its tail (``AI_API_KEY``, ``X-API-Key``)."""
    return _WHOLE_CREDENTIAL_NAME.fullmatch(name.upper().replace("-", "_")) is not None


#: Every literal label name the file lists for a value that is a secret by its name alone: the JSON
#: members and the headers (lower-cased, as they are matched in any case).
_SECRET_FIELDS = frozenset(
    name.lower() for section in ("json_members", "headers") for name in _section(section)["names"]
)


def names_a_secret_field(name: str) -> bool:
    """Whether a structured field called `name` (a tool call's argument, a nested map's key) holds
    a secret by its name alone: a credential's name (`names_a_credential`), or one of the file's
    JSON-member or header names, in any case (``password``, ``client_secret``, ``x-api-key``)."""
    return names_a_credential(name) or name.lower() in _SECRET_FIELDS


def stable_cut(text: str, head: int, tail: int) -> tuple[int, int]:
    """Where an excerpt of `text` kept as ``text[:head] + <marker> + text[tail:]`` may end its head
    and start its tail so that `scrub` reads it back as itself (issue #999).

    A persisted excerpt is scrubbed again on every save, so a cut that leaves a value open makes the
    next save read the marker as that value and grow the excerpt past its share: the cap's fixed
    point gone, and a marker naming a size no longer true. So the head backs off before every value
    or label the cut reaches, as `bounded`'s cut does (`_whole_values`), and neither end splits a
    redaction marker. It does not back out of a token run as `bounded` does: that guards a
    length-gated rule shown a cut key, and the text here is already redacted, so the backoff would
    only empty the head of a long word. The result never lengthens the excerpt."""
    head = _whole_values(text, head)[0]
    for marker in (REDACTED_VALUE, REDACTED):
        start = text.rfind(marker, max(0, head - len(marker) + 1), head + len(marker) - 1)
        if start != -1 and start < head < start + len(marker):
            head = start
        start = text.rfind(marker, max(0, tail - len(marker) + 1), tail + len(marker) - 1)
        if start != -1 and start < tail < start + len(marker):
            tail = start + len(marker)
    return head, max(head, tail)


def configured_values() -> list[str]:
    """The agent's own configured secrets, by value, longest first: every environment variable
    whose name names a credential (`names_a_credential`), and every credential the process holds as
    a `Secret` it was told is one, each at least `CONFIGURED_VALUE_FLOOR` characters long.

    Read on every call, never cached: the environment can change under a running process, and a
    cache of these values would be one more place a credential sits in plain text."""
    candidates = [value for name, value in os.environ.items() if names_a_credential(name)]
    candidates.extend(known_secrets())
    # Stripped, as a vendor echoes a key: an ``agent.env`` value can carry a trailing newline.
    values = {value.strip() for value in candidates}
    return sorted((v for v in values if len(v) >= CONFIGURED_VALUE_FLOOR), key=len, reverse=True)


def _value_spans(text: str) -> list[tuple[int, int]]:
    """Every place a configured secret stands in `text`, in order. Each value is found with
    `str.find`, never compiled into a pattern: `re` keeps every pattern it compiles in a module-level
    cache, and that would be a credential held in plain text for the life of the process."""
    spans: list[tuple[int, int]] = []
    for value in configured_values():
        at = text.find(value)
        while at >= 0:
            spans.append((at, at + len(value)))
            at = text.find(value, at + len(value))
    spans.sort()
    return spans


# --- a text file a tool saved (issue #999) --------------------------------------------------------

#: The suffixes of the text files `redact_file` will open, lower-cased: the page snapshots, console
#: and network logs and saved pages a browser tool writes, and the plain text, markup and data
#: formats any tool's capture is written in. **Anything else is never opened**: an image, a video,
#: an archive, a trace, a PDF, a file with no suffix. That is how an image is left byte-identical
#: without its bytes being read to tell.
TEXT_SUFFIXES = frozenset(
    {
        ".csv",
        ".har",
        ".htm",
        ".html",
        ".json",
        ".jsonl",
        ".log",
        ".markdown",
        ".md",
        ".ndjson",
        ".tsv",
        ".txt",
        ".xml",
        ".yaml",
        ".yml",
    }
)

#: The largest file `redact_file` reads. A capture bigger than this (a long network log) is left as
#: it is and the caller says so, rather than read whole into memory after every call that wrote it.
MAX_FILE_BYTES = 16 * 1024 * 1024


def is_text_file(path: Path) -> bool:
    """Whether `path`'s suffix is one `redact_file` opens (`TEXT_SUFFIXES`)."""
    return path.suffix.lower() in TEXT_SUFFIXES


def redact_file(path: Path) -> int | str:
    """Redact the text file at `path` in place: how many secrets it blanked, or why it left the file.

    Only a regular file with a text suffix (`TEXT_SUFFIXES`), no larger than `MAX_FILE_BYTES`, whose
    bytes are UTF-8, is changed, and only when `scrub` changes its text; any other file is left
    byte for byte as it was, a file that is not text never opened. The open refuses a final symlink
    (``O_NOFOLLOW``) and cannot block or take a terminal (``O_NONBLOCK``, ``O_NOCTTY``), and what it
    opened must still be a regular file.

    **Rewritten in place, never through a temporary file**: the same inode, owner and mode, and
    nothing a crash could leave beside the capture for someone to clean up. The cost is stated: a
    process killed during the write leaves the new text's head over the old text's tail, which is
    no worse than the file before. Every OS error is a reason, never a raise.
    """
    if not is_text_file(path):
        return "it is not a text file"
    flags = os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return f"it could not be opened ({exc.strerror or exc})"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "it is not a regular file"
        if info.st_nlink > 1:  # rewritten in place, it would change every other name it has
            return "it has another hard link"
        if info.st_size > MAX_FILE_BYTES:
            return f"it is larger than {MAX_FILE_BYTES} bytes"
        with open(fd, "r+b", closefd=False) as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                return f"it is larger than {MAX_FILE_BYTES} bytes"
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return "it is not UTF-8 text"
            redacted, count = scrub_counted(text)
            if redacted == text:
                return 0
            handle.seek(0)
            handle.write(redacted.encode("utf-8"))
            handle.truncate()
            handle.flush()
            os.fsync(fd)
    except OSError as exc:
        return f"it could not be redacted ({exc.strerror or exc})"
    finally:
        os.close(fd)
    return count
