# The Secret-Shapes File

The harness redacts secrets from every text it writes down: its log lines, what it files into an agent's memory, and the text files a tool saves in its capture folder (issue [#999](https://github.com/basecradle/basecradle-harness/issues/999)). What it counts as a secret is defined once, and that definition is **public data**, shipped in every release as one JSON file. The fleet's own scans and log pipeline read the file, so every reader works from the same definition. None of them imports a harness module, because the harness's modules are private and change without notice.

The harness reads the same file: its redaction module (`_redaction`) builds every rule from it, so the file is the only place a shape lives.

## Where It Is

Inside the wheel, and inside an installed package, the file is at:

```
basecradle_harness/data/secret-shapes.json
```

You can read it without importing the harness. From an installed package (an editable install included):

```python
import importlib.util
import json
from pathlib import Path

# Finds the installed package without running any of it.
spec = importlib.util.find_spec("basecradle_harness")
path = Path(spec.submodule_search_locations[0], "data", "secret-shapes.json")
shapes = json.loads(path.read_text(encoding="utf-8"))
```

You can also read it straight out of the wheel PyPI publishes for a version, as a zip member of that name, with no install at all.

## What a Reader May Rely On

- **`format` is `basecradle-harness-secret-shapes`, and `format_version` is `1`.** Check both before you trust a field.
- **A field is added, but never renamed, removed or repurposed, without a `format_version` change.** A reader must ignore fields it does not know. A new field does not change the version, so it never breaks a reader that ignores it.
- **Every section carries a `reading_version`, a whole number that moves when, and only when, what that section reads changes** (issue [#1062](https://github.com/basecradle/basecradle-harness/issues/1062)). What a section reads is its fields and the readings this page states for it, and most of a reading is stated here rather than in a field, so a release can change what a section takes with no field moving. A reading this page states for several sections at once (a gap before a value, a quoted value across lines) moves the number of every section it reads for. A reader that keeps its own copy of a section in step with the file keys that on the section's name and its `reading_version`, never on its fields or its `note`, which is prose and changes with a reworded sentence. Every number was 1 at 0.224.0, where it stands for everything this page stated for that section at that release, and it only ever counts up. It is no `format_version`: a moved number changes what a section reads, never the format a reader parses.
- **Rules change without a format change.** A new vendor key, a new label name, or a different minimum ships in a release as an edit to the file, in a reviewed PR. The file a release carries is exactly what the harness at that version redacts.
- **Regular-expression fragments use the syntax Python's `re`, RE2 and VRL share**: character classes, alternation, `{m,n}` and `(?:…)`, never lookaround or backreferences. A label name is a literal, never a pattern.
- **The fields define what a secret is; how a text is read for one is stated on this page.** How a value is found once its label is (a quoted value, an escaped quote at any depth, a JSON string's close, a gap after the label) is the harness's reading, stated in the sections below, and each reader implements its own: the harness's is in its code, and the fleet's log pipeline has its own. A reader whose reading follows the harness's tells that it has moved by the section's `reading_version`.

## A Gap Before a Value

**Wherever a section below says a value follows its label, a gap may stand between them** (issue [#1035](https://github.com/basecradle/basecradle-harness/issues/1035)): a run of whitespace (a non-breaking space and the Unicode line separators included) and C0 and C1 control characters, DEL among them. The harness skips it and redacts the value, and the gap goes with the value, so `A_TOKEN=<TAB>K9…`, `A_TOKEN=<ESC>K9…` and `A_TOKEN=<CR><LF>K9…` are each written `A_TOKEN='<a redacted value>'`. A gap is exactly what a log renderer that flattens a line before scrubbing it makes one space, so a reader that flattens first and one that scrubs raw text find the same value. A gap that runs to the text's end opens no value. The cost is stated: a word of prose after a label and a gap is read as its value.

## A Quoted Value Across Lines

**A credential-named assignment whose value is still inside a quote at a line break is read on to that quote's close, when it stands within 100 lines** (issue [#1039](https://github.com/basecradle/basecradle-harness/issues/1039)): `PRIVATE_KEY="-----BEGIN …` over many lines and a closing `"` is written `PRIVATE_KEY='<a redacted value>'`, and what follows the shell word the closing quote ends is kept. Only a single `'` or `"` left open at the break counts: a value whose quote closed before it (`PASSWORD='abc'`, then prose on the next line) is not read on. **Only the quote's first close counts, and only when no letter, digit or underscore follows it**: what follows an apostrophe inside a word of later prose (`That's`, `don't`, `I'll`, `'90s`), which therefore closes nothing. Anything else may follow a value's close (a blank, a period, a backtick, a redirect, another quoted piece), and the value then takes the rest of its shell word. A quote that does not close that way within those lines is read as it always was, to the first line break, so prose after an unbalanced quote is kept byte for byte. The stated cost: a quote in later prose that no word character follows within those lines, as a plural possessive (`the users' accounts`) or a closing quotation mark (`said "fine".`), costs every line up to it. A line break counts as one whatever character makes it (a CR LF counts once). This is the harness's reading, after a credential name only, where the value is known to be a credential; it only ever adds to what the value's own reading takes, so it never ends earlier than the router's, which ends a quote at a line break. A log line is flattened to one line before it is scrubbed, so this reading changes nothing there.

## What Neither Half Catches

The file has two halves: the agent's own configured secrets, matched by value, and the shapes, matched wherever they appear. **A key that is not one of the agent's configured secrets and has none of the listed shapes is caught by neither.** That covers an unlisted vendor's key the agent was handed in a message, read on a page, or keeps in a file the harness never loaded. This is why the agent is told that a secret put anywhere else *may* be redacted, never that it will be.

## Shape

```json
{
  "format": "basecradle-harness-secret-shapes",
  "format_version": 1,
  "documentation": "https://github.com/basecradle/basecradle-harness/blob/main/docs/secret-shapes.md",
  "note": "…",
  "markers": {},
  "configured_values": {},
  "vendor_keys": {},
  "credential_assignment": {},
  "bearer": {},
  "query_parameters": {},
  "api_key_assignment": {},
  "headers": {},
  "json_members": {},
  "private_key_armor": {},
  "heartbeat_url": {}
}
```

- `documentation` is the URL of this page.
- Every section, and the file itself, may carry a `note`: prose on what it means and why.
- **Every section carries a `reading_version`.** A change to a section's readings, in a field or in what this page states, moves its `reading_version` in the same pull request; a change that leaves what it reads alone (a reworded `note`, a clarified sentence here) moves nothing. `tests/test_secret_shape_readings.py` holds the rule as far as a test can: it binds each number to the section's fields and to what the harness writes for the section's proof cases (`tests/data/secret-shape-readings.json`, recorded by `scripts/record_secret_shape_readings.py`), so a field or a case read differently under an unchanged number fails, as does a number moved with no field or case changed or added at it. A reading changed where no proof case reaches is the residual, so a change to a reading adds the case that shows it.

### `markers`

| Field | Meaning |
|---|---|
| `redacted` | What stands where a secret stood (`[redacted]`), but for a credential-named assignment's value. |
| `redacted_value` | What stands where a credential-named assignment's value stood, its name kept: `GH_TOKEN='<a redacted value>'`. It is one shell word with a space at its fourth character, so the fleet's log canary never reads it as a value and a second redaction leaves it as it is. It is the router's marker, byte for byte. |

In memory, a redacted exchange is still filed: the marker stands where the secret stood, and the rest of the exchange is kept. There is no second marker for memory, and no part, length or hash of the value is kept anywhere.

### `configured_values`

The agent's own secrets, matched **by value**, wherever they appear.

| Field | Meaning |
|---|---|
| `names` | Which rule decides that a name names a credential: `credential_assignment`, its `words` and `tail`, applied to the whole name (capitals, digits and `_` before the word, nothing after the tail). An MCP server's `env` key or header name is read upper-cased, with `-` as `_`. |
| `minimum_length` | The shortest value a bare match blanks (20, the floor the vendor-key rules use). A shorter value is still blanked where a credential name introduces it, by `credential_assignment`, but never on its own, so an ordinary word is never taken out of a memory. |

The values are the agent's environment variables whose names name a credential (`BASECRADLE_TOKEN`, `AI_API_KEY`, `NTFY_DM_TOKEN`), and every credential the harness holds under such a name. The file lists no value, ever: a reader that wants this half reads the values from the agent's own configuration.

### `vendor_keys`

`rules` is a list, tried **in order**. Each rule:

| Field | Meaning |
|---|---|
| `vendors` | Whose keys these are, in prose. |
| `prefix` | A regular-expression fragment the key starts with. |
| `run` | A character class: what follows the prefix. |
| `minimum_run` | How many characters of `run` follow the prefix, at least. |

A key is `(?:prefix)run{minimum_run,}`. A match glued to a letter, digit or combining mark before it, whose run holds no digit and no uppercase letter, is a word (`task-specification`, `disk-quota-exceeded`), not a key.

### `credential_assignment`

| Field | Meaning |
|---|---|
| `words` | The words that make a name a credential's. |
| `tail` | The one tail a name may carry after its word (`_BASE`, for `SECRET_KEY_BASE`). |
| `value_stops` | The characters the fleet's log canary ends a value at. |
| `value_minimum_length` | The canary's shortest value. |

A name is `[A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)(_BASE)?` followed by `=`. Its value, after any gap, is redacted whatever it looks like, and the name is kept. This is the fleet log canary's `credential_assignment` rule, `[A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)(_BASE)?=[ ]*[^ ",}]{8,}`.

**The value is read as the shell reads a word**, so a quoted value or a `"$(…)"` goes whole, and **so is a value a JSON writer escaped** (issue [#1058](https://github.com/basecradle/basecradle-harness/issues/1058), the router's reading since basecradle-router#580): outside every quote, a `"` after a whole run of `2**d - 1` backslashes, `d` from 1 to 4, opens a piece that goes to the quote after exactly that run, where a blank, `,`, `}`, `)`, `]`, `;`, a record break, a `"`, a backslash or the text's end follows it. Inside the piece a quote escaped more deeply is the piece's. A piece opens only where it reaches its close without first meeting a record break, a bare `"`, a `'`, a backquote, a `(`, a `${`, a quote after an even run, a quote escaped less deeply, or one at its own depth that no word's end follows, so a value is never read shorter than its word alone, and `A_TOKEN=\"K9a K9b\" next=1` is written `A_TOKEN='<a redacted value>' next=1`. After the close the word goes on as a shell word. **The stated cost**: a raw `"` there (the close of the JSON string the value stands in) opens a quote, so the rest of the record goes with the value: `{"m":"API_KEY=\"a b\"","n":"keep"}` is written `{"m":"API_KEY='<a redacted value>'`, which no longer parses. Ending the value at that quote would keep the record, and in the router's proof it shipped five fabricated secrets that this reading hides, since a shell word reads on past a `"`. **Every value is read without the piece too**, and both readings are taken, by `redact_credentials` as by the router and by the scrub: a value the piece lengthens can take a later name as a quote's text (`A_TOKEN=\"a b\",'B_TOKEN=' K9c`), which that reading never searches, and the reading without the piece finds the name and takes its value. A quote still open at a record break is read on to its close (issue [#1039](https://github.com/basecradle/basecradle-harness/issues/1039)) only where the value opened it with no piece, so the record after it is kept.

### `bearer`

| Field | Meaning |
|---|---|
| `scheme` | The scheme word, matched in any case, followed by a gap. |
| `token` | A character class: the token's characters. |
| `minimum_token` | The shortest token. A shorter one is a word (`Bearer token missing`). |

A token a quote or a substitution opens (`'`, `"`, a backquote, `$'`, `$(`, `${`) is the shell word it opens, read as `credential_assignment` reads a value's word, so a JSON-escaped piece after the quote's close is the token's too (issue [#1058](https://github.com/basecradle/basecradle-harness/issues/1058)): `auth: Bearer "x"\"K9a K9b\" next=1` is written `auth: [redacted] next=1`. A token that itself begins with an escaped quote (`Bearer \"…`) is not one a quote opens, and is read as before.

### `query_parameters`, `api_key_assignment`, `headers`, `json_members`

Each holds `names`: literal label names, matched in any case.

| Section | Where the label stands, and what goes |
|---|---|
| `query_parameters` | After `?` or `&`, then `=`: the value, after any gap, to the next `&` or whitespace. |
| `api_key_assignment` | Anywhere, then `=`: the value, after any gap and any opening quote and the gap after it, to the next `&`, `"` or whitespace. |
| `headers` | Followed by `:` or `=>`, or by a quote and then `:`, `=`, `=>` or `,`, a gap allowed before each: the value, after any gap and any opening quote and the gap after it, to the next whitespace, quote, backslash or `&`. |
| `json_members` | As the whole name of a JSON member whose value is a string, a gap allowed around its `:`: the string's contents, its quotes kept, read to its close past any control character but a C0 record break (a line break, NUL, `\v`, `\f`, `\x1c`–`\x1e`). |

A `headers` or `api_key_assignment` value is also read whole two more ways, beside the reading above and never in its place, so a value holding a blank goes whole (issue [#1055](https://github.com/basecradle/basecradle-harness/issues/1055), the servers' readings of basecradle-router#564):

- **A value its label opened with a quote** (`"`, `'`, a `headers` value's `b'`, or a quote escaped by `2**d - 1` backslashes, `d` from 1 to 4) goes to that quote's close, which stays. A `"` reads JSON's escapes; a `'` and an escaped quote never cross a bare `"`, and an escaped quote closes only after exactly its opener's backslashes. The close must stand at a word's end: a space, a tab, `,`, `}`, `)`, `]`, `;`, a record break or the text's end after it, and after any close but a raw `"`'s also a `"` or a backslash. A quote that closes nowhere else opens nothing (`msg="set api_key=" next=1`), and the value is the reading above alone.
- **An `api_key_assignment` value that opens with a closed `${…}`**, after any gap and any quote, escaped or not: the expansion, its blanks included, then the rest of the value as the reading above takes it.

### `private_key_armor`

A private key in its armor, recognised by what it is, whatever name stands in front of it, or none (issue [#1039](https://github.com/basecradle/basecradle-harness/issues/1039)). An armor line is `-----BEGIN ` or `-----END `, then `label`, then `-----`.

| Field | Meaning |
|---|---|
| `label` | A regular-expression fragment: the armor's label. Every label ending in `PRIVATE KEY` (`PRIVATE KEY`, `RSA PRIVATE KEY`, `EC PRIVATE KEY`, `OPENSSH PRIVATE KEY`, `ENCRYPTED PRIVATE KEY`), or in `PRIVATE KEY BLOCK` (OpenPGP). A public key and a certificate are not secrets, and their armor is not matched. |
| `maximum_length` | How far an armor reaches: its END line ends at most this many characters from its BEGIN line's first dash. |
| `body` | A character class: the characters of an armor's body (base64, and OpenPGP's checksum). |
| `minimum_body_line` | The shortest body line read where an armor's other line is missing. |
| `header` | A regular-expression fragment: the names of the header lines an armor may carry right after its BEGIN line (RFC 1421's `Proc-Type:` and `DEK-Info:`, RFC 4880's `Comment:`, `Version:`, `Hash:`, `Charset:`, `MessageID:`). |

Three readings:

- **An armor that closes**: from a BEGIN line to the first END line after it, whole, whatever stands between them (headers, a checksum, escaped line breaks, a line a log renderer flattened), when that END line is within `maximum_length` and no other BEGIN line comes first. The END line's label need not be the BEGIN line's, since no reader of this file has backreferences. As one regular expression, a linear engine's: `-----BEGIN <label>-----[\s\S]*?-----END <label>-----`, the BEGIN line and the END line each followed by no other BEGIN line between them.
- **An armor that opens and never closes there** (a reply cut off inside the key, a truncated paste, an armor longer than `maximum_length`): the BEGIN line, its header lines (at most eight, each after exactly one line break, raw or escaped, a CR LF counted once: a `header` name, a colon, a blank, and the rest of that line up to a line break; taken only when a body line follows them), and after them each line that is a run of at least `minimum_body_line` characters of `body`, separated by a gap or by a whitespace character written escaped (`\n`, `\r`, `\t` or `\f` after any number of backslashes, as a JSON file writes one; never `\b`, a backspace, which no writer joins lines with). A `/` written escaped (`\/`, after any number of backslashes, its backslashes going with it) is one character of `body`, since PHP's `json_encode` writes every slash that way and base64 uses the slash (issue [#1053](https://github.com/basecradle/basecradle-harness/issues/1053)). The text after that body is kept as it was, so a BEGIN line quoted on its own in prose costs that line, each word of `minimum_body_line` or more `body` characters that follows it with only blanks or line breaks between, and up to eight lines opening with a `header` name before such a word. A cut key's last line, when it is shorter than that, is kept.
- **An armor that closes and never opened** (the rest of a key whose opening was already redacted, as in a reply resumed after a cut): the END line, the line just before it of any length (a last line, an OpenPGP checksum, and when it is a checksum, `=` and four base64 characters, the short last line before it too), and each line before that of at least `minimum_body_line`, read back to the first that is not one, across the same separators, counting an escaped `/` once as the reading forward does (a checksum's `/` may be escaped too), and no further than `maximum_length`. **A line read back never starts inside a JSON escape**: not right after a backslash, and not right after a backslash, a `u` and at most three hexadecimal digits, judged from the text before it even where that lies past `maximum_length` (at most five characters, read only to refuse a start, never taken). A line that would start inside one starts at its first place that does not, and is counted from there toward `minimum_body_line`. So a body glued to an escape (`x\t…`, `\u00e9…`, `\"…`) starts after the escape, which is kept whole, and the marker never stands after a lone backslash (issue [#1053](https://github.com/basecradle/basecradle-harness/issues/1053)). A lone END line always goes, as a lone BEGIN line does.

An armor longer than `maximum_length` is read by the other two: from its BEGIN line forward, and from its END line back. It goes whole when its body is lines of base64 after at most eight headers, as a real key's is.

Each reading also takes the escaped line breaks right after the armor (`\n` as a JSON string ends a key with one), so when an armor stands inside one JSON string, the marker stands before the string's closing quote and the record still parses.

Stated costs and residuals:

- **Whatever stands between a BEGIN line and an END line goes, as the decision requires ("whole, wherever it stands")**, up to `maximum_length` of it: prose about an armor (`A PEM starts with -----BEGIN PRIVATE KEY-----, then base64, then -----END PRIVATE KEY-----.` keeps `A PEM starts with [redacted].`), and in a capture file, a BEGIN line in one JSON string and an END line in a later one take every record between them, so that file may no longer parse. The word just before a lone END line goes with it, since a word can be a key's last line.
- **A second scrub can take more than the first** where an armor, or a quoted value read across lines, ends right before text a rule reads a `[redacted]` into: a literal rule glued to it (`&key=-----BEGIN PRIVATE KEY-----…`), or a JSON member still open after it. That is the class 0.220.0 already carried (`&key=&key=$'`), with one more way in. It only ever takes more, never keeps anything.
- **A body character right after a backslash is kept** where a line is read back from its END line: every run of backslashes is read alike, because one level of escaping deeper (JSON inside a JSON string) the character after an escaped backslash is an escape's letter, and splitting it from its backslash would leave the inner record broken. So a key's line that follows an escaped backslash (`\\MIIE…`) keeps its first character, and a cut `\u` escape keeps the characters standing where its digits would; where what is left of such a line is shorter than `minimum_body_line`, the whole line is kept. A real key's lines are 64 or 70 characters long, so this costs one character in practice.
- **Not matched at all**: an armor with four dashes (`---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----`), a PuTTY `.ppk` file's `Private-Lines:`, a URL-encoded armor (`-----BEGIN%20PRIVATE%20KEY-----`), and a PEM encoded again as base64 (a Kubernetes secret's `LS0tLS1CRUdJTi…`).
- **Where an armor's other line is missing**, or it is longer than `maximum_length`, the body is read line by line, so a body whose lines carry a prefix (a timestamp, `> `, `# `), a JSON escape inside a line other than `\/` (`\u002f`, `\"`), a header not named in `header`, more than eight headers, a header indented or after a blank at the BEGIN line's end, or a header value with a backslash before an `n` or `r` (`Comment: C:\new`) ends the reading there, and a cut key's last line under `minimum_body_line` is kept. A whole armor within `maximum_length` goes whole whatever its lines hold.

### `heartbeat_url`

| Field | Meaning |
|---|---|
| `path` | The path segment that makes a URL a Better Stack heartbeat URL. Its secret is the path, so the URL goes from its scheme (when it has one, so a userinfo before the host goes with it) or else from `path`, to the end of its run of non-whitespace. |

## Where the Harness Applies It

| Text | When | Covered |
|---|---|---|
| A log line | As it is written. | Every line the harness logs through its handler. |
| An exchange filed into memory | Before any memory provider sees it, so before it is split into drawers or written as a file. | Every exchange the wake files (`_wake.WakeAgent._observe`). An exchange the redaction cannot run on is not filed at all. |
| The session transcript (`sessions/<timeline>.json`) | On every save, before its caps cut anything: the file is rewritten from the turn on every save, so it is redacted where it is recorded, never after. | Every message's text, every tool result, every tool call's arguments (a string under a field whose name names a secret, such as `password` or an `x-api-key` header, is blanked whole at any depth), and every server-side tool's recorded input. The turn in flight keeps reading the value, and every later turn loads the redacted form. The arguments of an interrupted platform create are kept whole until its re-issue writes a result, because the recovery re-issues it from those bytes. |
| A fact the memory tool stores | Before it is written. | The SQLite store's value. A write whose key holds a secret is refused, because two keys redacted alike would overwrite each other. |
| A text file a tool saved | After the call that wrote it. | Under a stdio MCP server's working directory: every text file in `.playwright-mcp/`, and every text file the call's own arguments named, that the call wrote. Only files with a text format's suffix are opened, so an image is never read. A path that runs through a link once the call has run, and a file with another hard link, are refused. Nothing in the agent's config home, `~/.config`, `~/vault`, `~/wallets`, `~/.ssh` or `~/.gnupg` is ever read for redaction or changed. |

**A reply cut off at its output budget and the resume that finished it are redacted as one text** (issue [#1020](https://github.com/basecradle/basecradle-harness/issues/1020)). They are two messages of one reply, and a secret the cut fell inside is in neither: its opening can match a shape and be blanked while the rest opens the continuation, where nothing recognizes it. So the transcript, the resume's journal line, and the exchange handed to memory redact the continuation together with the text it continues, and each piece's own reading is taken too, so joining does not cost a piece a redaction it makes alone. A resume in a later wake has the fragment only as it was saved, where a key it ended inside is already `[redacted]`; a piece that ends in that marker takes the run of key and URL characters opening the next piece with it (ASCII letters, digits and `._~+/=%&?:@-`; never a quote, a bracket, a comma or a blank), which errs toward redaction. A redaction across a cut, or ending exactly at one, is written after the cut, so a saved transcript reads back as itself. What the harness writes of the resume holds none of the tail of a secret a cut fell inside. What was written before the resume existed is not rewritten: the fragment's own journal line, and an adapter that files each exchange as it comes (`mempalace-previous`), keep the opening of a key no shape knew at that length. The `mempalace` adapter, which holds the fragment until the resume finishes it, puts every piece back as the one redaction left them, except when the resume's first message after the cut is not its last (it called a tool first), where the pieces it holds are kept as they are.

Each redaction outside the log is counted on one INFO line, `secrets redacted kind=<exchange|fact|capture> count=<n>` (`docs/telemetry.md`), and never carries the text.

Nothing already filed is rewritten: the rule redacts going forward.
