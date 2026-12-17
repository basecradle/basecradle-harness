# The Telemetry Contract

Every line the BaseCradle Harness writes to its journal, every field on each line, what each field means, who fills it, and when it is absent. **This page is the contract**: the dashboards exist to compare vendors, which is only possible if every vendor's facts land in the same lines with the same meanings, so the BaseCradle Harness emits nothing this page does not define. `tests/test_telemetry_contract.py` reads this page and fails the build on any head or field outside it.

## The Ruling

@origin, 2026-10-31 (issue #757): **the fleet's telemetry is contract-first.**

- A new provider adapter is mapped *into* this contract. It never introduces a field, a head, or a category of its own.
- When a vendor reports something this contract cannot hold, or cannot report something it holds, **the work stops.** The misfit is filed `needs-capital` as a design question about the existing system — what the misfit is, and what it says about the contract — and goes to the founders through the capital. The contract changes first, for every adapter whose vendor has the datum, and only then does the vendor land.
- Where today's emission differs from this page, the difference is listed under [Known Violations](#known-violations), each with the issue that removes it. That table is the only place a departure may live.

This page describes the **target** contract. A field the target defines that no adapter emits yet is part of the contract all the same; a field adapters emit today that the target retires is not, and is listed as a violation until it is gone.

## The Grammar

A structured line is one journal record:

```text
INFO llm end provider=openrouter purpose=main endpoint=StreamLake model=z-ai/glm-5.2 duration=42.96s tokens_in=764942 tokens_out=236 tokens_total=765178 cached_tokens=238277 cost=0.0445 outcome=ok call=12 generation_id=gen-1791030923-8abbrsSEsIk06gI224Fi
```

- **Severity**, then a space. It is the only place severity exists (`_observability.LOG_FORMAT`; the NOC's `level` column reads it).
- **The head**: one or more words naming *what happened* (`llm end`, `wake end`, `memory recall`). A head is a fixed literal, never composed from data. A head that states a verdict about a unit of work is colored as one span (`_observability.head`); a head that names a fact is plain.
- **Fields**: `key=value` pairs, separated by single spaces. A value is a bare token, or a double-quoted string when it holds a space, an `=` or a quote (`kv` quotes it, flattens it to one line, and bounds it at 240 characters, never cutting inside a token — except the unspoken `text`, which is never bounded; see [Where a Value Is Cut](#where-a-value-is-cut)).
- **The value rule**, in order, and it is one rule for the fleet: the BaseCradle Harness's `_observability._value` (and `_full_value`, the unspoken `text`), and the router's `logfmt.log_fields` render a value to the same bytes. (1) **Flatten**: every control character — C0, DEL and C1, Unicode's `Cc` exactly, ESC included — becomes a space, then every run of whitespace becomes one space, trimmed at both ends. A control character in a value is never legitimate: a newline splits a record, and an ESC quoted from a vendor's error body would paint a reader's terminal or Better Stack's rendered view with a color no emitter chose. (2) **Bound** at 240 characters (the BaseCradle Harness only). (3) **Quote** a value holding a space, an `=` or a `"`, and turn its own `"` into `'`, so a consumer counting `"` to stay outside quoted values is never fooled; a backslash passes through untouched. The palette (`head`, a verdict pair) is applied after a value is rendered, so it is the only ESC a line carries. `tests/test_observability.py` renders byte for byte the case that was the fleet's shared witness, basecradle-router's "a detail renders by the fleet's one value rule" (issue #806); the router's copy of that case retired with its `ai_otel_llm` remap, a third copy of this rule, when the stream translator replaced the builders' telemetry receiver (basecradle-router#486).
- **Absence is honest.** A field with nothing to say is omitted — never written empty, never written as a placeholder, and never as a zero the vendor did not state. `0` is kept where it is a fact ("posted nothing").
- **Consumers key on field names, never on positions** — with three anchors that are positional: the head itself and its first field (`llm end provider=` is the fleet's anchor for every model call and `tool end name=` for every tool use; every reader, the NOC and Better Stack included, anchors on them, so `provider` and `name` stay first on those lines), `billing`, which is always last on an `llm end` line, and `generation_id`, which is next to last there and last on a `tool end` line. A start line (`llm start`, `tool start`) is matched by no reader that counts, so it never meets these patterns.
- **Units are fixed.** `duration` and every other length of time is seconds with a trailing `s` (`3.41s`); a moment in time is ISO 8601 in UTC with a trailing `Z` (`2026-11-01T03:12:40Z`); `cost` is plain fixed-point US dollars (`0.0445`, never scientific notation, never negative); `chars` counts characters the model or a reader sees, never bytes; every `tokens_*` field is a count of tokens as the vendor billed them.

A line that is not of this shape is a **prose line** — see [Prose Lines](#prose-lines). Prose carries no fields.

### Field Meanings Are Fleet-Wide

A field name means **one thing on every head**. The NOC extracts several fields off *every* line regardless of head (`provider=`, `source=`, the severity token), so a name reused with a second meaning silently feeds the wrong column. Three fields are head-scoped by design, and their meaning is still one thing — only the vocabulary is the head's own:

| Field | One Meaning | Vocabulary |
|---|---|---|
| `kind` | The sub-class of the thing the head names. | Listed on each head. |
| `reason` | Why the head's verdict is what it is, as a **slug** — never prose. | Listed on each head. |
| `outcome` | The verdict on the unit of work the head names. | Listed on each head. |

### Common Fields

The fields below mean exactly this wherever they appear. A head's own table repeats the ones it carries, with who fills them on that head.

| Field | Meaning |
|---|---|
| `provider` | Who did the work. On a model call or a tool, the vendor that bills it (`AI_PROVIDER`'s value for the brain); on a memory line, the memory system's software, by the name its adapter was selected by (`mempalace` for the adapter issue #1011 built, `mempalace-previous` for the one before it, issue #1010). Software never names a head (issue #485); it appears only here. Always a lowercase slug, `^[a-z0-9._-]+$`, and never a display name (see [Identifiers](#identifiers)). |
| `model` | The vendor's model id the work ran on, exactly as configured. No grammar of the BaseCradle Harness's own (see [Identifiers](#identifiers)). |
| `timeline` | The uuid of the BaseCradle timeline the work is for. |
| `item` | The uuid of the message or task a wake is working. |
| `delivery` | The router's delivery id that spawned the wake (`BASECRADLE_DELIVERY_ID`); absent when the wake was not spawned by a router. |
| `step` | The engine step the unit happened in, as `n/max` (`5/24`): where in its turn a model call was made, or a reply was cut off. |
| `handle` | The platform handle of the item's author. |
| `duration` | Wall time of the unit the head names, in seconds. |
| `chars` | A character count of the text the head names. |
| `count` | How many of the head's subject this line accounts for — in `unit`, where the line carries one. |
| `unit` | The unit the line's quantities are counted in. |
| `executor` | Who ran the work the line names: `harness`, `mcp`, or `server` (the vendor, inside a model call). |
| `cost` | US dollars charged for the unit, as the vendor stated it or as the BaseCradle Harness computed it from the vendor's published rates. |
| `cost_basis` | `computed` when `cost` is the BaseCradle Harness's arithmetic over published rates; absent when the vendor stated the figure. Never present without `cost`. |
| `generation_id` | The vendor's own id for the **model call** (OpenRouter `gen-…`, OpenAI `chatcmpl-…`/`resp_…`, Anthropic `msg_…`, xAI and Google response ids). On a tool line, the id of the model call the tool ran inside. |
| `call` | The BaseCradle Harness's own id for one model-call attempt or one tool use, which joins a start line to its end (see [Identifiers](#identifiers) and [Starts and Ends](#starts-and-ends)). |
| `error` | Foreign error text — a tool's exception, an SDK's refusal — bounded. A breadcrumb to the failure, never the failure's record. |
| `source` | `probe` on a line manufactured by the fleet's own instrumentation (`_log_grammar`); absent on real traffic. The NOC's `source` label is extracted off every line and filters probes out of production charts, so this name carries no other meaning. |
| `agent` | The agent's slug, on a probe line only. |
| `threshold` | The configured level the head's decision compares against. |
| `limit` | The model's context ceiling in tokens. |
| `held` | How long something was held, in seconds. |

### Identifiers

Four values are identifiers a consumer joins on: a price table, a label map, a NOC column, a start and its end. Each has a grammar the BaseCradle Harness guarantees, or the page says it has none. An identifier is a machine token and never a display name; how a person reads one is a layer of its own (@origin, 2026-11-14, issue #889).

| Identifier | What It Is | What a Consumer May Rely On |
|---|---|---|
| `provider` | The vendor that bills the work, or the memory software (Common Fields). The brain's value is `AI_PROVIDER`; a describer's own stack's is `HARNESS_DESCRIBER_PROVIDER`; every other value is a slug in the BaseCradle Harness's code. | Always a lowercase slug, `^[a-z0-9._-]+$`. A configured value outside it, capitals included, is refused wherever the configuration is read to run or resolve the agent (`_basecradle.normalize_provider`: a wake, `--resolved-config` and `basecradle-harness-resolve` exit nonzero, a describer is `config:invalid_provider`), never folded and never run. The installer refuses it before writing, and `basecradle-harness-verify` reports it as `provider-invalid` and compares the overlay's recorded provider as written (issue #891). Every value the BaseCradle Harness writes itself is held to it by `tests/test_telemetry_contract.py`. |
| Provider display name | How a person reads a `provider`: the vendor's own casing (`xAI`, `OpenAI`, `OpenRouter`, `Refuseless`, `MemPalace`), never a lowercase slug and never forced Title Case. | One table, `_report._PROVIDER_LABELS`, keyed by slug. It never appears on a line. Every slug the BaseCradle Harness can write has an entry or a stated reason it has none (`tests/test_telemetry_contract.py`'s `NO_DISPLAY_NAME`), so a new Provider lands with its name in the same change. A generic vendor (an `AI_PROVIDER` the BaseCradle Harness does not know) has no entry, because the BaseCradle Harness knows nothing about it, and reads as its slug. |
| `model` | The vendor's own id for the model, passed through exactly as configured (`AI_MODEL`, or a second model's own setting). The BaseCradle Harness never rewrites it. | It is the id the vendor was sent, byte for byte, so it joins against the vendor's own model list and the BaseCradle Harness's rate tables. **No grammar is guaranteed**: the namespace is the vendor's, and some vendors publish ids with capitals or a `:` variant suffix. Every id in the fleet's inventory today (2026-11-15) is lowercase `[a-z0-9._/-]`; that is an observation, not a rule the BaseCradle Harness enforces. |
| `call` | The BaseCradle Harness's own id for one unit of work on an `llm start`, `llm end`, `tool start` or `tool end` line: a model-call attempt or a tool use (issue #1102). A start carries one, and its end carries the same; an end that stands alone carries one of its own. | A short decimal token (`17`), unique within the wake that wrote it: one counter per process, which is one wake, minted in one place (`_observability.new_call`) and shared by both heads, so a value names one unit whichever head carries it. It is never unique across wakes: join on it within one wake, never alone. An `llm` line carries the wake's `delivery` where the wake has one; a `tool end` carries only its `timeline`, so it is joined to its start by `call` between the bookends of the wake that wrote both. It is not the vendor's id for the call, which is `generation_id`. |
| A tool's `name` | The name the agent was offered the tool under: a BaseCradle Harness tool's own name (`messages`, `web_fetch`), the BaseCradle Harness name of a vendor's server-side capability, or an MCP tool's `<server>__<tool>`, built from the server's name in the agent's configuration (`mcp/<server>.json`, or the key of its `mcpServers` wrapper) and the tool name the server reports. | `^[A-Za-z0-9_-]{1,64}$`, the function-name grammar the model vendors require, for every tool the BaseCradle Harness ships (tested) and every MCP tool, which is sanitized and cut to it by construction (`_mcp.mcp_tool_name`) with the server's own case kept, so it is not guaranteed lowercase. A tool an operator drops into `tools/` names itself: the BaseCradle Harness does not check it, and a vendor refuses a name outside the grammar. On an `unknown_tool` refusal the `name` is whatever the model called, so it has no grammar there. An MCP server's name reaches a line inside a tool's `name` and in `wake start`'s `mcp_servers`, in both places sanitized the same way (a tool's `name` is then cut to 64 characters, so a server name of more than 62 is cut there and not in `mcp_servers`). |

### Where a Value Is Cut

**A cut never falls inside a token.** `kv` bounds a value at 240 characters (`_observability.bounded`), and the cut backs off to the last character outside a `[A-Za-z0-9_-]` run, so a token is either whole or absent, never a prefix. A value that is one such run past the bound is omitted. The same rule governs where a record too long for the journal is split, unless the run is half the record's budget long ([One Line, Opened by the BaseCradle Harness](#one-line-opened-by-the-basecradle-harness)). Every site that truncates free text bound for a log line uses `bounded`: `kv`, the direct-message tool's ntfy refusal, the log-grammar probe's `journalctl` error, and the exception texts that reach `error=` (the Vertex and Anthropic inline-media refusals, the prune watermark's read error); so do the stall note's and the outage notice's quoted vendor error, which are posted rather than logged.

**A value is logged as it was written.** The BaseCradle Harness redacts nothing in a log line (issue #1077); a fleet server's lines are redacted where they leave the server.

### Starts and Ends

A model-call attempt and a tool use each write two lines: a **start**, just before the request goes out or the tool runs, and an **end**, which is the line the head always wrote (@origin, 2026-12-15, issue #1102). Both carry the same `call`. The start is how a reader sees work in flight; it carries nothing to count, and no reader counts it. The pairs are `llm start` and `llm end`, `tool start` and `tool end`; every other head is unchanged.

- **Every start has its end, with the same `call`.** A start with no end means the work is running now, or the wake died during it: killed (`SIGKILL`) or crashed. No path in the BaseCradle Harness returns, raises or retries past a start without writing its end. A model-call attempt runs inside `_observability.llm_attempt`, around the vendor request and the line written about its answer; a tool use runs inside `_observability.tool_use`, around the run. A wake stopped inside either (SIGTERM, the router's `stop-wake`) writes the end on its way out, `reason=stopped`. A stop that lands in the instant after an attempt's request returned and before its caller wrote the end leaves the start open, as a kill does.
- **One pair per attempt.** A retried model call is `llm start`, `llm end … outcome=retrying`, then a new `llm start` with a new `call`; the gap between that end and the next start is the wait. **One attempt has two ends, and it is the only one:** an attempt the vendor answered and the BaseCradle Harness could not use (an answer it could not read, a reply cut off at the output cap, or a last continuation that paused yet again) is ended by its billed `fallback` line, and the BaseCradle Harness's decision about it (`retrying` or `failed`) follows as a second `llm end` with the same `call` and the same `generation_id`, as it always followed that billed line. A reader pairing starts with ends takes the first end with the `call`. A Claude Code builder's stream says when an attempt failed and nothing when the next one goes out, so the router's translator writes the next attempt's `llm start` directly after the `retrying` end: a call waiting to be retried reads as running, and the last end's `duration` is still the whole wait.
- **Every purpose** starts and ends: `main`, `memory` and `helper`.
- **An end may stand alone**, with a `call` of its own, where nothing ran that the BaseCradle Harness saw start: a tool the vendor ran inside a model call (`executor=server`); a call the engine refused before running it (an unknown or withheld tool, a server-side built-in called as a function, unusable arguments, a BaseCradle Harness elision marker, a repeated refusal); and a model call that ended before any request went out: a second model refused for its configuration (no key, no SDK or no provider list), or a call whose request could not be built, which the caller ends with its `failed` line. A fault raised after an attempt has ended on its own line (a defect in what the adapter does with an answer it already logged) is a second `failed` line standing alone after it, never the attempt's end. A Claude Code builder has three more ends that stand alone, because its stream never shows the call beginning: a subagent's model call (written at the close of the run, from the subagent's transcript), a subagent's failed call, and the closing `purpose=helper` remainder, which is not one call.
- **A Claude Code builder's start still open when its run answered** is work the router's stream translator could not place in the stream. It is ended at WARNING with no duration: `llm end … outcome=failed reason=invalid_response` or `tool end … outcome=error reason=invalid_response`.
- **A start never says what the work was asked to do.** A `tool start` carries the tool's `name` and `executor`, and nothing of the call's arguments: no command, URL, query, prompt or text. An `llm start` carries no message. The start helpers are never handed them, and a test pins it.
- **What an end leaves out for a stated reason, its start leaves out for the same reason**: a call made outside the engine's step loop has no `step`, and a call made outside a wake has no `timeline` or `delivery`.

## The Palette

The fleet's journal is colored with four ANSI SGR colors and a reset (@origin, 2026-08-17), and **this section is where each tier is defined, once, for the whole fleet**: the BaseCradle Harness, the router (its daemon lines and its stream translator) and the NOC's color corpus adopt these values, so a color means the same thing in a Live Tail whichever program wrote the line. A color wraps a **whole token** — a head, or a whole `key=value` pair — and never lands inside one, so every substring search over the plain line still matches the colored one. A token no tier names is plain: an unrecognized verdict is never guessed at a color. A non-empty `NO_COLOR` turns every BaseCradle Harness line plain (`_observability.color_enabled`).

| Tier | Color | SGR | Means |
|---|---|---|---|
| Success | Green | `\x1b[32m` | A unit of work began or ended well, or recovered. |
| Bookend | Blue | `\x1b[34m` | The neutral close of a wake, whatever its verdict; the `outcome=` pair on the same line carries the verdict. |
| Warning | Yellow | `\x1b[33m` | In-between: a skip, a deferral, a block, a retry, a degradation. Nothing failed yet, and something did not go as asked. |
| Operator's Choice | Yellow | `\x1b[33m` | Neither success nor failure: an outcome an operator chose, such as stopping a wake (the capital, 2026-11-03, issue #799). It is never Red, because nothing failed. |
| Failure | Red | `\x1b[31m` | A unit of work failed. |

Every colored token is followed by the reset, `\x1b[0m`. The two Yellow tiers share one SGR on purpose: a reader sees *neither success nor failure* at a glance, and the tier's name says which kind.

The BaseCradle Harness's members (`_observability._VERDICT_VALUES` for the `outcome=` pairs, `_observability.head` for the heads):

| Tier | Heads | `outcome=` Values |
|---|---|---|
| Success | `wake start`, `wake continuing`, `wake billing_recovered`, `Wake breaker RESET`, `palace scrub` (an apply that found nothing to remove), `palace prune` (a dry run that offered no group, an apply or a restore that skipped nothing, a discard) | `ok` |
| Bookend | `wake end` | — |
| Warning | `wake skipped`, `wake deferred`, `wake truncated_turn`, `wake stalled`, `wake billing_blocked`, `degraded`, `Wake breaker TRIPPED`, `palace scrub` (a dry run), `palace prune` (a dry run that offers a group, an apply or a restore that skipped something) | `degraded`, `retrying`, `refused`, `fallback`, `deferred` |
| Operator's Choice | `wake stopped` | `stopped` |
| Failure | `wake failed`, `wake reported_failure`, `post failed`, `cleanup failed`, `cleanup blocked`, `palace scrub failed`, `palace prune failed`, `palace scrub` (an apply that removed what the BaseCradle Harness mined) | `error`, `failed` |

The four heads of model calls and tool uses (`llm start`, `llm end`, `tool start`, `tool end`) are fact heads and stay plain on every line: a head span would sit inside the `llm end provider=` and `tool end name=` anchors every reader matches. Their `outcome=` pairs are colored like any other.

The Operator's Choice tier's members across the fleet today: `outcome=stopped` (the router's `stage=wake` line, and the BaseCradle Harness's `wake end`), `event=wake_stopped` (the router), and the BaseCradle Harness's `wake stopped`. The router's members of the other tiers are its own `logfmt.PALETTE`, pinned by its `tests/test_logfmt.py`; its Warning tier includes `outcome=deferred`, a wake that exited `75` and is scheduled to be tried again (basecradle-router#527, the router's half of basecradle-harness issue #951). The BaseCradle Harness's `wake end` says the same word for the same ending (issue #957): a wake that gives up on an outage while another attempt follows ends `outcome=deferred`, and so, since issue #962, does a wake whose exit `1` another of the router's quick tries follows (its `try=`, which the router logs as `event=wake_retry`, not as a deferral); only the last attempt or try, or a wake nothing follows, ends `outcome=error`. `tests/test_telemetry_contract.py` holds the BaseCradle Harness to this section: the SGR of every tier, and the `outcome=` vocabulary in both directions.

## Model Calls

### `llm start`

**One line per model-call attempt, written just before its request goes out** (`_observability.llm_attempt`, the only emitter; issue #1102). Its end is the attempt's `llm end`, with the same `call` (see [Starts and Ends](#starts-and-ends)). It names the call and where it sits, and nothing more: no message, no tokens, no cost, no verdict.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | As on `llm end`. Always the first field. | The adapter making the request. | Never. |
| `purpose` | As on `llm end`. | The adapter, from a `capture_llm_call` around the call, else `main`; a caller that names its own (the reranker, search grounding). | Never. |
| `kind` | As on `llm end`. | As `purpose`. | As on `llm end`. |
| `model` | As on `llm end`. | The adapter. | Never. |
| `timeline` | As on `llm end`. | The wake, ambiently. | As on `llm end`. |
| `delivery` | As on `llm end`. | The wake, ambiently. | As on `llm end`. |
| `step` | As on `llm end`. | The engine, ambiently. | As on `llm end`. |
| `call` | The attempt's id (see [Identifiers](#identifiers)). Always last. | `_observability.new_call`. | Never. |

### `llm end`

**One line per model-call attempt, whatever its purpose and whatever its outcome** (`_observability.log_llm_call`, the only emitter, and `log_llm_retry`, which writes through it). It is the end of the attempt's `llm start`, and carries its `call` (see [Starts and Ends](#starts-and-ends)); until issue #1102 it was the only line and its head was `llm`. A model call is one unit of work, so it has one head, and how the attempt ended is its `outcome` (issue #782, ruled 2026-11-03). A retry, a refusal, an unusable answer and a final failure are outcomes of the call, never heads of their own. There are two kinds of line. **A billed line** records what the vendor did with an attempt it answered: `ok`, `refused` or `fallback`, with the tokens and cost it billed. **A decision line** records what the BaseCradle Harness did with an attempt that brought back no usable answer: `retrying` or `failed`, with no cost on it, because the attempt returned no usage to price. That is a fact about the line, never about the bill: a vendor may still charge an attempt that failed after it began generating (refuseless confirmed it, 2026-11-12), and such a charge never reaches an `llm end` line; it shows only in the vendor's own spend counter, which [`key spend`](#key-spend) reads where the vendor states one. An attempt the vendor answered and the BaseCradle Harness could not read writes both: its billed `fallback` line (the adapter reads the answer before it writes the line, `_observability.read_answer`), then the decision that followed, naming the same `generation_id`. An answer that could not be read is known to be one only by its bill (the usage the vendor stated or a charge it named) or by the vendor's word that it stopped at the output cap: a body with none of these was no answer (a vendor's error envelope, such as Refuseless's `model_unavailable`, with no `output`, no `choices` and no `usage`), and its attempt writes the decision line alone, `reason=invalid_response`, with the vendor's own code and message as the give-up's `detail` where the body states them (issue #1029). The reason is `truncated` when the answer stopped at the output cap (a tool call's arguments cut off, issue #788: the vendor's stop reason says so, or the output it billed reached the call's cap) and `invalid_response` otherwise (a body that did not parse). Neither double counts, because only billed lines are calls. Every line carries the fields its outcome requires (see [Outcomes](#outcomes)), so any producer can write its model work here: a BaseCradle Harness wake, a Claude Code builder (written by the router's stream translator), or a library caller. Each fills the fields it has and omits the rest. The head and its first field, `llm end provider=`, are the NOC's anchor for every call, cost and duration series, and the NOC counts a **call** as a line on it whose `outcome` is neither `retrying` nor `failed` (basecradle-noc#1212). Every reader in `basecradle-noc` and on Better Stack anchors on `llm end provider=`; the old spelling, `llm provider=`, is never written by this package again.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | The vendor that bills the call. | Every adapter. | Never. |
| `purpose` | What the model was doing for the agent: `main` (the brain's own turn, and its compaction summaries), `memory` (a memory-system call, e.g. the reranker), `helper` (a second model working for the brain, e.g. the describer, a model call a tool makes, or a Claude Code builder's auxiliary call). | `log_llm_call`; `main` by default. | Never. |
| `kind` | The job within `purpose`: `rerank` (memory); `image.describe`, `video.describe`, `search.grounding` (helper). | The caller that names the job. | `purpose=main`, or a producer that names no job (a builder's auxiliary call). |
| `endpoint` | The **serving upstream** a router dispatched the call to (`StreamLake`, `DeepInfra`), read off the router's own routing metadata. | The router adapters (`serving_endpoint`). | A direct-to-vendor call — the vendor *is* the endpoint. |
| `residency` | Where the vendor ran the call: the location or inference geography the vendor reports, else the one the request pinned (`us`, `global`, `europe-west4`). `global` means the vendor chose. | Adapters whose vendor reports or accepts a location (Google, Anthropic). | The vendor has no notion of location. |
| `model` | The model id. | Every adapter. | Never. |
| `duration` | Seconds the call took; for a call that needed retries, the caller's whole wait. | Every adapter, or the capturing caller. | `outcome=retrying` (the wait is on the line that ends the call); a call that never reached a vendor (a config-class fault); or the producer cannot state the call's time (a Claude Code builder's subagent call, whose beginning its stream never shows; its closing `purpose=helper` remainder, which is not one call; a start its translator could not place). |
| `tokens_in` | Every input token the vendor billed for the call — uncached, cached, cache-written, and any prompt tokens a server-side tool added. | Every adapter, from vendor usage. | The vendor stated no usage, or stated only zeros; always on `retrying` and `failed`. |
| `tokens_out` | Every output token the vendor billed — the reply **and** any reasoning or thinking. | Every adapter. | As `tokens_in`. |
| `tokens_total` | Exactly `tokens_in` + `tokens_out`. Never the vendor's own total. | Every adapter. | As `tokens_in`. |
| `cached_tokens` | The part of `tokens_in` read from the vendor's prompt cache. The only trustworthy witness that caching works. | Every adapter whose vendor reports it. | The vendor reports no cache read. |
| `cache_write_tokens` | The part of `tokens_in` written to the vendor's prompt cache on this call. | Every adapter whose vendor reports it. | The vendor reports no cache write. |
| `tokens_reasoning` | The part of `tokens_out` spent on reasoning or thinking, as the vendor counted it. It normally fits inside `tokens_out`, and a consumer must not rely on that: a vendor can report more reasoning tokens than output tokens on a call stopped at its output cap (Together serving `z-ai/glm-5.2` through OpenRouter, 19 against 16, the same in OpenRouter's own generation record; issue #1046). The BaseCradle Harness carries both counts as stated and never clamps one to fit the other, so `tokens_out` − `tokens_reasoning` can be negative. | Every adapter whose vendor reports it, on every purpose. | The vendor reports none — never an invented zero. |
| `cost` | US dollars for the call's tokens. Tool fees are never folded in when the vendor states them apart (they belong on the tool's line). | Vendor-stated (OpenRouter `usage.cost`, xAI ticks) or computed (`_<vendor>_rates.py` over the public prices file, [`prices.md`](prices.md), or refuseless's live price list, `_refuseless_pricing.py`). | Unstated and unpriceable: an unknown model, tier, or host, a price list that could not be read, or a price the list does not state (see `cost unpriced`); always on `retrying` and `failed`, which returned no usage to price. |
| `cost_basis` | `computed`, beside a computed `cost`. | `cost_basis()`. | A vendor-stated cost; no cost. |
| `cost_gap` | Why a call that billed tokens carries no `cost`, in the reason its `cost unpriced` line names, on every call it applies to: `rates_unavailable`, a live price list has not been read (issue #874); `unknown_model`, the table or list holds no row for the model; `not_reported`, the row or the call's own usage does not state what the figure needs (issue #876); `unpriced_tier`, the table carries the model and not the rate band the call was served on (a Flex, Priority or batch tier, a traffic class, a prompt past a long-context threshold the model has no row for, a geography with no multiplier, a location class or billing day no row covers); `unpriced_host`, the client is aimed at a host whose price is not the table's. The `cost unpriced` line is written once per wake per gap and cannot say how many calls a gap covered, or that a second gap covered any once the first was written; each call's own line can, so the calls are counted rather than inferred: a wake with one unpriced call and a wake with all of them unpriced once read alike. Every adapter that computes a cost fills it, from a table (issue #878) or a live list. A new value is a change to this page. | The adapters that compute a cost: OpenAI on any host it is aimed at and refuseless (`_openai._cost`, `_openai._listed_cost`), Anthropic and Google (`_cost`, Google's grounded `search` line included), and the describer's line from what it captured. | A `cost`; a call that reported no usage; an adapter that computes no cost (a vendor-stated one, or none stated); always on `retrying` and `failed`. |
| `outcome` | How the attempt ended: `ok`, `refused`, `fallback`, `retrying` or `failed` (see [Outcomes](#outcomes)). | The adapter for an answer it could not read; the caller that judged the attempt; `ok` when nothing judged it. | Never. |
| `category` | The vendor's own refusal category, as a slug. | The adapter. | Not `outcome=refused`, or the vendor gave none. |
| `attempt` | The BaseCradle Harness's attempt number of the call, as `n/total`: the attempt being retried, or the attempts a final failure made. | `_retry.Retry`; `1/1` on a compaction call, which is never retried. | Not `retrying` or `failed`; a fault found before any vendor was reached (a missing key, an unbuildable SDK), which made no attempt; a producer that does not count them. |
| `reason` | Why the attempt was not `ok`: a fault slug on `retrying` and `failed` (`rate_limited`, `server_error`, `transport`, `timeout`, `invalid_response`, `truncated` (a tool call cut off at the output cap, issue #788), `context_length`, `payload_too_large`, `tool_schema`, `api_error`, `provider_error`, `internal`, `undecodable_video`, `config:<cause>`, and `stopped`, on `failed` only: the wake was stopped while the request was out (issue #1102)), or an answer slug on `fallback` (`truncated`, `empty_response`, `missing_parts`, `parse`, and `invalid_response` for an answer the vendor billed that could not be read). An unreadable answer that stopped at the output cap (the vendor's stop reason says so, or the output it billed reached the call's cap) is `truncated`, never `invalid_response`, on its billed line and on the decision that follows, so a runaway is told apart from a malformed body. An HTTP 504 is `timeout` on every vendor: a deadline ran out, the vendor's or the BaseCradle Harness's. A fault known only by its HTTP status is named by [Fault Slugs](#fault-slugs), the same words on every producer. | Whoever saw the fault, or the caller that judged the answer (`_observability.call_outcome` draws the split). | `ok` and `refused`. |
| `detail` | The vendor's or adapter's own text explaining `reason`. | The caller. | Nothing to explain. |
| `retry_after` | The wait the vendor asked for on the failed attempt. | `_retry.diagnostics`. | The vendor hinted none. |
| `provider_code` | The upstream's own status code inside a router's error body. | `_retry.diagnostics` (OpenRouter). | Not a routed failure. |
| `routing_attempt` | The router's own attempt counter (`0` = reached no upstream). Never the BaseCradle Harness's attempt. | `_retry.diagnostics` (OpenRouter). | As `provider_code`. |
| `attempts` | The router's per-upstream account of who refused (`parasail:429,coreweave:429`). | `_retry.diagnostics` (OpenRouter). | As `provider_code`. |
| `timeout` | The budget the timed-out attempt ran out of, seconds. | `_retry.Retry`; the engine's give-up. | `reason` is not `timeout`, the budget is unknown, or the deadline was the vendor's. |
| `timeout_scale` | The multiple of the fitted budget the retry gets. | `_retry.Retry`. | Not `retrying reason=timeout`. |
| `next_timeout` | The budget the retry gets, seconds. | `_retry.Retry`. | As `timeout`, on `retrying` only. |
| `next_in` | Seconds until the next attempt. | `_retry.Retry`. | Not `retrying`. |
| `surface` | Where a memory recall ran: `turn0` (before the turn) or `tool` (the memory tool). | The reranker. | Not `purpose=memory`. |
| `pool` | How many candidates the reranker was shown. | The reranker. | As `surface`. |
| `picked` | How many of them it selected. | The reranker. | As `surface`, or no answer to pick from. |
| `subject` | What a helper call was about: the file names of the media described. | The describer. | Not a describe. |
| `timeline` | Common: the wake the call belongs to. | The wake (`_observability.in_wake`), ambiently. | The call was made outside a wake (a builder, a library caller). |
| `delivery` | Common. | The wake, ambiently. | As `timeline`, or as Common. |
| `step` | Common: the engine step the call was made in, so a wake that died at step 5 of 24 says so on the line of the call that ended it. | The engine (`_observability.at_step`), ambiently. | The call was made outside the engine's step loop (a Turn-0 recall, the reserve summary, a builder). |
| `call` | The attempt's id, the same as its `llm start` carried (see [Starts and Ends](#starts-and-ends)); on a decision line, the attempt it decides about, carried out of the attempt on the exception (`_retry.diagnostics`); on an end that stands alone, one of its own. Rendered after the wake context, before `generation_id`. | `_observability.log_llm_call`. | Never. |
| `generation_id` | The vendor's id for the call. Rendered next to last. | Every adapter (`generation_id`). | The response named none. |
| `billing` | `byok` — the cost is on the operator's own provider invoice, not the router's credits. Always last. | `_observability.byok`. | Billed the ordinary way. |

#### Outcomes

Each outcome has a strict set of fields it requires and a set it never carries, so the contract stays verifiable: `tests/test_telemetry_contract.py` renders every outcome and holds each line to its row. Every line also carries `provider`, `purpose`, `model` and `outcome`.

| Outcome | Means | Requires | Never Carries |
|---|---|---|---|
| `ok` | The vendor answered and the answer was used. A billed line. | — | `reason`, `category`, `attempt` |
| `refused` | The vendor refused the content. That is its final word, never retried, and the call was billed. A billed line. | `duration` | `reason`, `attempt` |
| `fallback` | The vendor answered (and billed) and the answer could not be used: the caller judged it unusable, or the adapter could not read it (`invalid_response`). An answer the adapter could not read is a `fallback` only when the vendor stated usage for it, named a charge, or said it stopped at the output cap (`truncated`); a body with none of these was no answer (a vendor's error in place of one), and its attempt is a `retrying` or `failed` line alone. A billed line. | `reason` | `category`, `attempt`, `next_in` |
| `retrying` | No usable answer, and the BaseCradle Harness will re-issue the request (a vendor's error in place of an answer included). A decision line: no cost on it, because the attempt returned no usage to price. | `attempt`, `reason`, `next_in` | `duration`, `tokens_in`, `tokens_out`, `tokens_total`, `cached_tokens`, `cost`, `cost_basis`, `cost_gap`, `category` |
| `failed` | No usable answer, and the BaseCradle Harness will not re-issue this request: the call ended there. A decision line: no cost on it, because the attempt returned no usage to price. A context overflow is `failed` too; the compaction that follows asks a different, smaller question as a call of its own. | `reason` | `tokens_in`, `tokens_out`, `tokens_total`, `cached_tokens`, `cost`, `cost_basis`, `cost_gap`, `category`, `next_in` |

**Severity is a rule of the line, and every producer follows it** (capital ruling, 2026-11-03, issue #786). A `failed` line is ERROR in exactly two cases:

- **A BaseCradle Harness brain call the engine gave up on** after a transient fault exhausted its retries. It replaces the prose ERROR give-up line it retired, one for one, so the page that line raised is unchanged. This is the case the ruling names. **Except while the router's next attempt follows** (issue #957, `_attempts.another_attempt_follows`): the give-up ends the wake on an outage, which exits `75` and is tried again, so the line is WARNING. A give-up the engine catches itself (the reserve summary's) never reaches the wake, no attempt follows it, and it stays ERROR on every attempt.
- **A BaseCradle Harness second model's `config:` failure** (the reranker, the describer, search grounding), the first in a wake; a repeat in the same wake is DEBUG. A config-class fault is dead until a human acts, so it pages once. This is the second-model rule (`CLAUDE.md` → Second Models), which the ruling leaves as it stands.

Every other `failed` line is WARNING: a brain call that ended any other way (the wake's own lines carry the verdict a human acts on, `wake reported_failure` and `wake failed`), a second model's runtime-class failure, and **every failed call a Claude Code builder makes**, its auxiliary `purpose=helper` calls and their `config:` causes included, until basecradle#726's open question, whether a builder's failed call pages, is ruled. A `retrying` line is always WARNING, and so are `refused` and an unreadable answer's `fallback`. A wake that dies of a model call therefore writes two lines about two units: the call's `llm … outcome=failed timeline=… step=…`, and the wake's own `wake failed`. On an outage another of the router's attempts follows, the call's line is WARNING and the wake writes no `wake failed`; its `wake end … outcome=deferred` is the wake's line (issue #957). A resume's timeout on the BaseCradle Harness's own budget is the turn's fault, not an outage: its wake exits `0`, so its give-up stays ERROR on every attempt (`Engine.resuming`).

The NOC's reading (basecradle-noc#1212): every series that counts, times or prices **calls** reads the billed lines, `llm end provider=` lines whose `outcome` is neither `retrying` nor `failed`. No reader counts an `llm start` line. The match is unanchored, because the verdict token is colored on every box. Retries and failures are series of their own, by `provider` and `purpose`.

#### Fault Slugs

**One vocabulary, every producer** (capital ruling, 2026-11-03, issue #786). A BaseCradle Harness adapter, the router's stream translator, reading a Claude Code builder's failed call, and any producer that comes later name a failed attempt in the same words, the BaseCradle Harness's, so one series counts them all. A fault a producer knows only by what the transport told it is named by this table, and by nothing else:

| What the Producer Saw | `reason` |
|---|---|
| No HTTP answer: the connection failed, or broke before an answer was read (DNS, TCP, TLS, a reset) | `transport` |
| HTTP `401` or `403` | `config:auth` |
| HTTP `402` | `config:billing` |
| HTTP `404` | `config:model_not_found` |
| HTTP `413` | `payload_too_large` |
| HTTP `429` | `rate_limited` |
| HTTP `504` | `timeout` |
| Any other HTTP `5xx` | `server_error` |
| Any other HTTP status | `api_error` |

The ruling set the transport, `401`/`403`, `429`, `504`, `5xx` and catch-all rows. The `402`, `404` and `413` rows are statuses the BaseCradle Harness already names by the status alone, carried here so that the table is the BaseCradle Harness's words, which is what the ruling adopts for every producer.

A producer that knows more than the status names the more specific cause, and only from the `reason` row's list. A wait that ran out of the producer's own deadline is `timeout`, not `transport` (`_retry.connection_reason`, from the error's type, else its cause). A refusal whose body the BaseCradle Harness reads is named for what the body says: `context_length` (a `400` or `413` that says the context overflowed), `config:billing` (OpenAI's `insufficient_quota` on any status, Anthropic's `billing_error`, Google's `BILLING_DISABLED` on a `401`/`403`, or out-of-funds text), a routed refusal's `config:<cause>` (OpenRouter's region and provider-list `404`s), `tool_schema`. A word that is neither in this table nor in that list is a change to this page, never a producer's own.

### `provider`

The one trace that a vendor runs under the generic OpenAI-compatible profile (`_basecradle`), written once per wake: a misspelled known vendor is a legal slug and runs generic, and this line is what says it lost its conventions.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `profile` | `generic`. | `_basecradle`. | Never. |
| `provider` | Common. | `_basecradle`. | Never. |
| `sdk_surface` | The SDK surface the adapter speaks (`chat`, `responses`). | `_basecradle`. | Never. |
| `host` | The endpoint's host. | `_basecradle`. | Never. |

### `turn truncated`

A brain reply the vendor stopped at the output budget (`_engine._note_truncation`).

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | Common. | The engine. | Never. |
| `model` | Common. | The engine. | Never. |
| `finish_reason` | The vendor's own word for why it stopped (`length`, `max_tokens`, `REASON_MAX_LEN`). | The adapter's `last_finish_reason`. | Never. |
| `step` | Common: the step the reply was, as `n/max`. | The engine. | Never. |
| `outcome` | `unfinished` — the cut-off reply ended the turn, which stays pending; `continued` — the turn went on. | The engine. | Never. |
| `reason` | `output_budget`. | The engine. | Never. |

### `usage unreported`

One INFO note, once per wake per model and kind, when a helper call's vendor returned a usage block of nothing but zeros — usage in the shape of an answer that states nothing (`_describer._note_unreported_usage`). A call with no usage block at all writes no note.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | Common. | The describer. | Never. |
| `purpose` | As on `llm end`. | The describer. | Never. |
| `kind` | As on `llm end`. | The describer. | Never. |
| `endpoint` | As on `llm end`. | The describer. | As on `llm end`. |
| `model` | Common. | The describer. | Never. |

### `describe repeated`

The describer answering again from its once-per-wake memo instead of calling a model (`_describer._once`). Not a call: no `llm end` line is written for it.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `purpose` | As on `llm end`. | The describer. | Never. |
| `kind` | As on `llm end`. | The describer. | Never. |
| `model` | Common. | The describer. | Never. |
| `subject` | As on `llm end`. | The describer. | Never. |
| `outcome` | As the first describe's `llm end` line said: `ok`, `refused`, `fallback` or `failed`. | The describer. | Never. |

## Tools

### `tool start`

**One line per tool use the engine runs, written just before the tool runs** (`_observability.tool_use`, the only emitter; issue #1102): a BaseCradle Harness tool or an MCP server's tool, never one the engine refused and never a vendor's server-side tool, whose ends stand alone. A Claude Code builder's stream shows a tool use before the permission decision, so a use its permissions refuse has a `tool start`, and its `tool end` is `outcome=error reason=withheld`. Its end is the use's `tool end`, with the same `call` (see [Starts and Ends](#starts-and-ends)). It names the tool, who runs it and where the use sits, and **never what the tool was asked to do**: no argument, command, URL, query or prompt.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `name` | As on `tool end`. Always the first field. | The engine. | Never. |
| `executor` | `harness` or `mcp`. | The engine. | Never. |
| `timeline` | Common: the wake the use belongs to. | The wake, ambiently. | The use is outside a wake (a library caller). |
| `delivery` | Common. | The wake, ambiently. | As `timeline`, or as Common. |
| `step` | Common: the engine step the use ran in. | The engine, ambiently. | The use ran outside the engine's step loop (the recovery's re-issue of an interrupted create). |
| `call` | The use's id (see [Identifiers](#identifiers)). Always last. | `_observability.new_call`. | Never. |

### `tool end`

**One line per tool use, whoever executed it** — a BaseCradle Harness tool, an MCP server's tool, or a tool the vendor ran server-side inside a model call (`_observability.log_tool`, the only emitter). For a use the engine ran, it is the end of the use's `tool start`, and carries its `call`; a server-side tool and a call the engine refused before running it end alone (see [Starts and Ends](#starts-and-ends)). Until issue #1102 it was the only line and its head was `tool`. Tool calls and tool spend are both read off this one head; there is no second definition of "tool". The engine writes the line for a BaseCradle Harness or MCP tool, with what the tool's vendor work recorded on its meter while it ran (`_observability.metered`); the engine's own refusal of a call (an unknown or withheld name) is `executor=harness`, since the BaseCradle Harness is what answered it. An adapter writes the line for a server-side tool, one line per model call per tool, right after that call's `llm end` line — or before it, when the caller holds its `llm end` line back to judge the answer (`capture_llm_call`); `generation_id` is the join either way. A failed run of a BaseCradle Harness or MCP tool writes a second, WARNING `tool end` line carrying `name`, `target` when the run named one, `error`, and the use's `call`, so the failure's text joins to its step; a failed server-side tool has a vendor code and no text, so it has no companion and its line is itself a WARNING.

**A tool that answers the model with its failure has still failed** (issue #822). Feeding a failure back is how a model recovers, so most failures reach the engine as a plain string. The tool says so through `_observability.tool_failed`, which returns the text unchanged and records the verdict on the run's meter; an MCP server says so with `isError`. The verdict is structural and never read off the result's text, because a shell command or a fetched page may begin with the word `Error`. A result cut at a size limit is not a failure: the line stays `ok` and carries `cut_at`, recorded through `tool_cut` (issue #892).

**An answer is not a tool error** (issue #892). A tool whose request reached the far end and got an answer did its work, whatever the answer says: a fetch answered `404` is `outcome=ok` with `status=404`, never `error`, and writes no WARNING. The tool records the answer through `tool_answered`. So a run of agents guessing URLs is counted by `status`, not hidden in a failure rate, and a reader filtering for warnings sees a broken fetch and nothing else. `error` stays for a request that got no answer (a timeout, a refused connection, a TLS failure) and one the BaseCradle Harness itself refused.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `name` | The tool's name as the agent knows it (`messages`, `generate_image`, `web_search`, `web_fetch`, `code_execution`, an MCP tool's name). A server-side tool carries the BaseCradle Harness name of the capability, not the vendor's internal block type. Its grammar is in [Identifiers](#identifiers). | The engine; an adapter for a server-side tool. | Never. |
| `executor` | Who ran it: `harness`, `mcp`, or `server` (the vendor, inside a model call). | The engine; the adapter. | Never. |
| `provider` | The vendor that ran or billed the tool's work — the brain's vendor for a server-side tool; the media or search vendor a BaseCradle Harness tool called. | Whoever knows the vendor. | The tool reaches no billed vendor (platform tools, memory). |
| `kind` | The shape of the work, for metered media and search: `image.generate`, `image.edit`, `video.generate`, `audio.transcribe`, `search.web`, `search.grounding`. One dotted vocabulary with `charge`'s `kind`. | The tool or adapter. | Unmetered work. |
| `model` | The vendor model the tool's work ran on. | The tool or adapter. | The tool used no model. |
| `count` | Billed or executed units on this line: searches, grounding queries, fetches, executions. A server-side tool writes one line per model call per tool, with its uses counted here — every use, a failed one included, so it can exceed the units a fee was charged on. | The tool or adapter. | A BaseCradle Harness run whose work stated no units (one image, one transcription). Always present on `executor=server`. |
| `duration` | Wall time of the run — for a media tool, the generation and the upload that follows it. | The engine. | `executor=server` — the work ran inside a model call its `llm end` line already timed. |
| `outcome` | `ok`, `degraded` or `error` (see [Tool Outcomes](#tool-outcomes)). No BaseCradle Harness or adapter path writes `degraded` on this head today: the fleet pages a person on it (basecradle-noc's *Tool Outcome Degraded*), so a shortfall nobody should be paged for, such as a cut output, is `ok` with the field that names it (`cut_at`). | The engine; the adapter from the vendor's result block. | The WARNING companion line. |
| `status` | What the far end answered the tool's request with, in the answering protocol's own vocabulary: an HTTP status code (`200`, `404`, `503`), or `nxdomain` when DNS answered that the host name does not exist. Written by `web_fetch` on every fetch whose answer it read, its final response's status after redirects (a body that fails mid-read is `outcome=error` with its fault slug and no `status`); a redirect to a host DNS says does not exist is `nxdomain` too, the server's broken redirect being its answer; the line is `outcome=ok` whatever the status. A name DNS says does not exist (`EAI_NONAME`, or glibc's `EAI_NODATA`) is `nxdomain`; a resolver that could not answer (`EAI_AGAIN` and the rest) is not an answer and is `outcome=error reason=fetch_failed`. One residual: macOS reports a host with no network at all as `EAI_NONAME`; the fleet's Linux reports it as `EAI_AGAIN`. | The tool, through `tool_answered`. | The request got no answer, or the tool records none (every tool but `web_fetch` today). |
| `cut_at` | The length, in characters, the result handed to the model was cut at: the agent got the head and a marker saying where it was cut, so the work was done and the line is `outcome=ok`. Written by the `shell` tool when a command's output passes its cap (30,000 characters by default), whether the command was still writing and was killed or had already exited, which is a race with the reader. | The tool, through `tool_cut`. | The result was not cut. |
| `target` | What the run asked the platform for, as `<kind>:<identifier>`, the identifier exactly as the call carried it (a uuid, a handle): `timeline`, `message`, `asset`, `task`, `user`, `webhook_endpoint`, `webhook_event`. On the WARNING companion only, beside `error`, because the platform's own text (`No record exists for the given UUID.`) does not say which one it could not find. Where a run makes more than one platform call, the last one it named before failing, which may not be the call that failed: an `edit_image` that read its source asset and then failed at the image vendor names that asset beside the vendor's error. | The platform tools, through `tool_target`, just before each call. | The INFO line; a run that names nothing (an engine refusal, a non-platform tool). |
| `reason` | Why it was not `ok`, as a slug. The engine's own refusals: `unknown_tool`, `withheld`, `server_side` (a server-side built-in called as a function), `elision_marker`, `invalid_arguments` (the call's arguments cannot bind to the tool's `run()` — an unknown, missing or misspelled name, or not an object; refused before the tool runs — or the tool itself refused what it was given: a required value for this action missing, an unknown action, a wrong confirm, an asset of the wrong kind or size), `repeated_refusal` (the same call, the same tool with the same arguments, was already refused with the same reason and the same words `_repeats.LIMIT` times in a row in this turn, so it was not run; a transient fault, one of `_retry.RETRYABLE_REASONS`, is never counted; one line per call refused, under the executor the call's own refusals named; issue #1038); a publish that carried a credential's value: `publish_refused` (see [`publish refused`](#publish-refused)); a tool that raised: `exception`; a BaseCradle Harness tool's vendor call that failed: the fault slug, as on `llm` (`rate_limited`, `server_error`, `transport`, `timeout`, `invalid_response`, `provider_error`); `config:<cause>` for a setup fault only a human can fix, such as `config:missing_api_key`, `config:auth`, `config:running_as_root`, `config:prompts_not_installed`, `config:provider` (a tool that runs only beside one brain, built beside another), `config:base_url` (an `AI_BASE_URL` that is not a URL); `memory_error` (the memory search failed, so its "no matches" means nothing); `platform_error` (the BaseCradle platform refused or failed the call); `tool_error` (an MCP server's own `isError` verdict); `stopped` (the wake was stopped while the tool ran, issue #1102); `fetch_failed` (`web_fetch` refused the URL — not https, no host, a non-public address — or could not complete it: a redirect loop, a redirect with no location, a resolver that could not answer; a server's error status is an answer, `outcome=ok` with its `status`); `refused` (a push service's verdict on the request). A shell command's output past the cap is not on this list: it is `ok` with `cut_at` (issue #892), where it was once `error reason=output_limit`. For a server-side tool, the vendor's own code or status, lowercased (`max_uses_exceeded`, `url_retrieval_status_error`, `outcome_failed`, `failed`, `incomplete`). | Whoever saw the failure. | `outcome=ok`. |
| `error` | Common; on the WARNING companion line only. | The engine. | `outcome=ok`, and a use cut off by a stop (`reason=stopped`), which has no text to show. |
| `cost` | US dollars of the tool's own fee — never model tokens, which are on the `llm end` line. | The tool or adapter. | No fee, or a fee nobody can price (see `cost unpriced`). |
| `cost_basis` | Common. | `cost_basis()`. | As Common. |
| `cost_gap` | Why a fee the BaseCradle Harness computes carries no `cost`, in the reason its `cost unpriced` line names, on every use it applies to (issue #880), with the meaning it has on `llm end`: `unpriced_host`, the tool's client is aimed at a host whose price is not the table's; `unknown_model`, the table holds no row for the model; `not_reported`, the vendor's answer does not state what the figure needs (an image call with no usage or no input split, or text output on a model with no text-output rate; a transcription stating neither a duration nor token counts the row prices; a grounded search that did not list the queries a per-query scheme counts). The once-per-wake line cannot count the uses a gap covered; this field does. | The tools and adapters that compute a fee: `generate_image` and `edit_image` (`_images._cost`), the assets tool's `listen` (`_audio._cost`), Google's grounded search (`_google.search`), and the server-side `web_search` fee on OpenAI and Anthropic (on any host but the vendor's own). | A `cost`; a fee stated by the vendor or by nobody (xAI's media, a router's searches); a tool that bills no fee of its own. |
| `timeline` | Common: the wake the use belongs to. | The wake, ambiently. | The use is outside a wake (a library caller). |
| `step` | Common: the engine step the use ran in, or the step whose model call a server-side tool ran inside. | The engine, ambiently. | The use is outside the engine's step loop (the recovery's re-issue, a Turn-0 describe). |
| `call` | The use's id: the same as its `tool start` carried, on the INFO line and on its WARNING companion alike; one of its own on an end that stands alone (see [Starts and Ends](#starts-and-ends)). Rendered after the fields the line always had, before `generation_id`. | `_observability.log_tool`. | Never. |
| `generation_id` | Common: the model call the tool ran inside, so a tool joins to its `llm end` line. Always last. | The adapter. | `executor` is not `server`, or the call's response named no id. |

#### Tool Outcomes

**One dimension, carried by two heads: `outcome` on `tool end` and on `charge`, with one vocabulary** (issue #822). It is what makes Tools a sibling of Wake, Helper LLM and Memory on the fleet's *Outcomes* charts. The field keeps the name every sibling head uses; `tool_outcome` is the NOC's name for the label it extracts from it.

| Outcome | Means | `reason` |
|---|---|---|
| `ok` | The work was done. The answer may still be bad news: a shell command that exited nonzero, a fetch the server answered `404`, a shell output cut at its cap (`cut_at`), or a confirm gate's preview. | Absent. |
| `degraded` | The work was done and is usable, with a shortfall the line names. | Required. |
| `error` | The work was not done, or cannot be used. | Required. |

A `charge` is on this dimension because a billed resource is tool-adjacent (see [`charge`](#charge)), and the shortfall known today is one about money: Steel's stated cost and the rate card disagreeing. It is never a `tool end` line, because a session is billed by the time it runs across zero or more tool uses (@origin, 2026-11-01). A clean `charge` is not a tool use, so a chart of tool outcomes counts every `tool end` line (the WARNING companion excluded, as `tool_calls` excludes it) and a `charge` only when it is not `ok`, which keeps the chart's total equal to the tool calls plus the sessions that went wrong.

### `cost unpriced`

One WARNING, once per wake per gap, naming a charge that is real and that the BaseCradle Harness cannot price — so a missing dollar is a counted fact rather than an absence nobody sees.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | Common. | The adapter or tool. | Never. |
| `model` | Common. | The adapter or tool. | The charge is not per-model. |
| `charge` | What carries no price: `tokens`, `container_time`, `browser_time`, `grounding`, `search`, `image`, `audio`. | The adapter, tool or producer. | Never. |
| `reason` | `unknown_model`, `unpriced_tier`, `unpriced_host`, `not_reported`, `rates_unavailable`. | The adapter, tool or producer. | Never. |

**A price read live, not from a table.** refuseless publishes its price on its models list rather than in a response, so its `cost=` is computed from that list (`cost_basis=computed`: the arithmetic is the BaseCradle Harness's, over the rates the vendor publishes) and its gaps are worded the way every table's are. `rates_unavailable` is the one reason only a live source can have: no list has been read, so the call is not priced. It is not held for the wake (issue #874): a failed read is read again on a later call after a wait that starts at 5 s and doubles to 5 minutes (never shorter than four times the failed read took), a list that names no model counts as a failed read, the first read that answers prices every call after it, and until one does a call is priced from the list this process last read on the same host with the same key, if that is under an hour old. `unknown_model` is a model the list has no row for, and `not_reported` a price the vendor did not state for what the call billed: a row with no usable US-dollar rate (no `pricing`, another currency, a missing rate, which includes a call that states cached tokens on a row with no cached rate), a usage block missing either token count, or a cache write, for which the vendor publishes no rate. A list that **answered** is not held for the wake either when its row could not price a call (issue #876: a read made during a vendor outage answered with no price on the model's row, and the 23 calls after it went unpriced): a gap the row decides (`unknown_model`, or `not_reported` for the row's rates) reads the list again on the same backoff (never sooner than four times the last read took), the held list still pricing what it can until a read answers and a read that answers never taking away a row's price (a row it states none for keeps the held row that did), while a gap the call's own usage decides (a missing count, a cache write) is never a reason to read again. A call that reported no usage at all states no gap: it has no tokens a price is missing for. Each of these lines is written once per wake, and every call that went unpriced for one also carries its reason as `cost_gap=` on its own `llm end` line, which is the count. A rate table's gaps are counted the same way (issue #878): every call an OpenAI, Anthropic or Google table cannot price carries `cost_gap=unknown_model`, `unpriced_tier`, `unpriced_host` or `not_reported` beside the one `cost unpriced` line, and a call that reported no usage states no gap there either.

**A tool's own fee** (issue #880). A fee the BaseCradle Harness computes for a tool use is stated the same way: one line per wake per gap, and the reason on the use's own `tool end` line as `cost_gap=`, which is the count. `search` is a server-side web search's per-call fee on a host whose price is not the table's (OpenAI's and Anthropic's `web_search`); `grounding` a grounded search's fee the table cannot count (Google); `image` an image made or edited through the Images API, and `audio` a recording transcribed, each named for the family of the `kind` its `tool end` line carries (`image.*`, `audio.*`). A tool states no gap in prose.

A `container_time` or `browser_time` gap is the charge the next head would carry: the day a vendor states its container time, or a browser vendor's session time gets a rate card, that charge is written as a priced `charge kind=compute.container` or `charge kind=browser.session` line and leaves this one. **The rule for the next value:** a gap in a charge billed per call or per use is named for what is billed (`tokens`, `grounding`, `search`, `image`, `audio`); a gap in a charge billed by a quantity of a resource is `<resource>_time` (or `_bytes`, `_storage` for a resource with no run time), and the sentence above names the [`charge`](#charge) `kind` that retires it. Either way it is generic in spelling, never a vendor's name or word, and a new value is a change to this page.

### `charge`

**One line per billed resource instance**: a dollar a vendor bills by a quantity of a resource — browser time in the vendor's own billing unit (`second` on Steel's current plans, `minute` on some older ones), container hours, a 15-minute GPU block, bytes, storage — rather than per call (@origin, 2026-11-01, on basecradle-noc#1153). It is neither a tool *use* nor a model call, so it has a head of its own, and every resource-billed product fits it without a new one.

```text
charge provider=<biller> kind=<what was bought> executor=harness|mcp|server unit=<billing unit> count=<quantity in that unit> [duration=<s>] [started=<iso>] [resource=<vendor resource id>] [generation_id=<model call it belongs to>] outcome=ok|degraded|error [reason=<slug>] cost=<usd> [cost_basis=computed] [vendor_usage=<vendor's own raw figure> vendor_unit=<its unit>]
```

- **Which head.** If the dollar can be attributed to one request from that request's own response, it is not a charge: tokens are on the `llm end` line, a per-search fee on the `tool end` line. If it is billed by a quantity of a resource across zero or more requests, it is a `charge`.
- **When it is written.** Once the vendor's figures are final. A late line is fine (the Steel launcher waits for its usage to land); two lines for one instance never are. An estimate written ahead of the final figure would be a contract change (`cost_basis=estimated` with a `supersedes=`), not built.
- **A charge nobody can price writes no `charge` line**: its gap is a `cost unpriced` line, as container time is today.
- **The dashboards are the registry's, not this page's.** Every charge today is tool-adjacent, so *Tool Cost* reads the dollars on `tool end` and `charge` lines while *Tool Calls* reads `tool end` lines only; a future `kind` family that is not tool-adjacent (`seat.*`) is a registry bucket change, never a contract change. *Spend by Provider* already sums every `cost=` on any head.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | The vendor that bills the resource. | The producer. | Never. |
| `kind` | What was bought, in the dotted vocabulary the `tool end` line's `kind` uses, so one query reads a family's spend whether a vendor bills it per use or per resource: `browser.session`, `compute.container`, `compute.gpu`, `storage.cache`, and any `tool` kind (`image.generate`, …). A new value is a change to this page. | The producer. | Never. |
| `executor` | Common: who ran the thing that incurred the charge. | The producer. | Never. |
| `unit` | Common: the billing unit `count` is in — `second`, `minute`, `hour`, `block_15m`, `gb`, `gb_month`, `seat_month`. An open set, listed here as it grows. | The producer. | Never. |
| `count` | Common: the billed quantity, in `unit`, rounded the way the vendor rounds it. | The producer. | Never. |
| `duration` | Common: how long the resource instance ran. | The producer. | The resource has no run time (bytes, storage). |
| `started` | The moment the resource instance started. | The producer. | The vendor states no start. |
| `resource` | The vendor's own id for the billed resource instance (a Steel session id, a container id). | The producer. | The vendor names no instance. |
| `generation_id` | Common: the one model call the charge belongs to (container time inside a call). | The adapter. | The charge belongs to no single model call. |
| `outcome` | `ok`, `degraded` or `error` (see [Tool Outcomes](#tool-outcomes)): `error` when the resource instance's run did not end cleanly, `degraded` when it did and the line's own figure cannot be vouched for. A run that failed is `error` even when its figure is also in doubt. A charge is written either way, because the vendor bills either way. | The producer. | Never. |
| `reason` | Why the line is not `ok`, as a slug. On `error`: `crashed` (the instance died while running), `startup_failed` (it never became usable), `timeout` (a deadline ran out — the vendor's or the producer’s — as on `llm end`). On `degraded`: `cost_divergence` (the vendor's stated cost and the published rates disagree), `no_rate_card` (a stated cost with no published rate to check it against), `stated_cost_<why>` (the vendor would not state the cost, so `cost` is computed: `stated_cost_unreachable`, `stated_cost_http_<status>`, `stated_cost_malformed`, `stated_cost_not_usd`, `stated_cost_unavailable`). Generic in spelling, so every vendor's failures map onto the same words: Steel's `browser_crashed` → `crashed`, `startup_failed` → `startup_failed`, `creation_timeout` → `timeout`. A vendor's word that fits none is a change to this page, never written verbatim. | The producer. | `outcome=ok`. |
| `cost` | Common: US dollars billed for the instance. | The producer. | Never (see above: an unpriceable charge writes `cost unpriced`, not `charge`). |
| `cost_basis` | Common. | `cost_basis()`, or the producer by the same rule. | As Common. |
| `vendor_usage` | The vendor's own raw figure for the instance, verbatim, when it reports one in a unit this page cannot yet price (a plan's credits, say) — kept for calibrating a computed `cost`. Generic, never a vendor-named field. | The producer. | The vendor reports no such figure. |
| `vendor_unit` | The unit `vendor_usage` is in (`credits`). | The producer. | `vendor_usage` is absent; never present without it. |

The first producer is the NOC's Steel browser launcher (see [Outside This Repository](#outside-this-repository)); nothing in this repository writes a `charge` line yet. Its per-session spend line, whose `cost` is the dollar Steel states, so it carries no `cost_basis` (these examples predate Steel's move to per-second billing, so they are in `minute`; a session today writes `unit=second`):

```text
INFO charge provider=steel kind=browser.session executor=mcp unit=minute count=7 duration=402.18s started=2026-11-01T03:12:40Z resource=01a19518-4c40-7c41-9f3e-5d8c1a2b4e60 outcome=ok cost=0.07
```

A session Steel released as `browser_crashed`, billed for the time it ran:

```text
INFO charge provider=steel kind=browser.session executor=mcp unit=minute count=2 duration=71.40s started=2026-11-01T03:20:05Z resource=01a19518-5b12-7d03-8e6a-2c4f9b7d1e83 outcome=error reason=crashed cost=0.02
```

A session whose stated cost the published rates do not reproduce:

```text
INFO charge provider=steel kind=browser.session executor=mcp unit=minute count=8 duration=471.02s started=2026-11-08T14:02:11Z resource=01a19518-7e44-7a12-b3c0-6f1d8e2a9c07 outcome=degraded reason=cost_divergence cost=0.0633
```

A session on a Steel plan whose rate the launcher's table lacks writes no `charge` line, and one `cost unpriced` gap instead:

```text
WARNING cost unpriced provider=steel charge=browser_time reason=unpriced_tier
```

And the container time Anthropic and OpenAI do not report today (`cost unpriced charge=container_time reason=not_reported`), the day either vendor states it:

```text
INFO charge provider=anthropic kind=compute.container executor=server unit=hour count=0.15 duration=540.00s resource=container_01Kq3vYk8NfT2mWc7RbJpLsX generation_id=msg_01Hn4wQz9PcR5tVb2LmXyKdE outcome=ok cost=0.0075 cost_basis=computed
```

### `direct_message sent`

The off-platform push to @origin's phone, delivered (`_direct_message`).

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `bytes` | The payload's size in bytes. | `_direct_message`. | Never. |
| `title` | The notification's title. | `_direct_message`. | Never. |

### `direct_message failed`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `bytes` | As on `direct_message sent`. | `_direct_message`. | Never. |
| `reason` | `transport` (ntfy never answered), `server_error` (it failed on its own side), or `refused` (its verdict on the request, a 4xx). | `_direct_message`. | Never. |
| `error` | Common. | `_direct_message`. | Never. |

### `tool_call_ids rewritten`

The engine made a response's tool-call ids unique (`_engine._unique_call_ids`).

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `renamed` | The ids rewritten, comma-separated. | The engine. | Never. |

### `re-issued`

An interrupted platform create re-run under its deterministic idempotency key (`_wake._reissue_interrupted_creates`).

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `tool` | The tool whose create was re-issued. | The wake. | Never. |
| `kind` | The create's kind (`message`, `task`, …). | `_idempotency`. | Never. |
| `ordinal` | The create's ordinal within its turn. | `_idempotency`. | Never. |
| `timeline` | Common. | The wake. | Never. |

## Wake Lifecycle

### `wake start`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The wake. | Never. |
| `trigger` | What fired the wake, as `<message\|event\|asset>:<uuid>`. | The router's arguments. | The router named nothing. |
| `provider` | The brain's vendor. | `describe_provider`. | Never (`unknown` for a third-party adapter that names none). |
| `model` | The brain's model. | `describe_provider`. | As `provider`. |
| `delivery` | Common. | The environment. | As Common. |
| `mcp_servers` | Every active MCP server, in load order, comma-separated, each by the sanitized name its tools' names begin with (`<server>__…`, grammar `[A-Za-z0-9_-]`, so no `,` inside one): `fetch,playwright,steel`. It is the journal's record, once per wake, that this agent runs beyond the safe-by-default tool set; until issue #892 that was a per-server WARNING on every wake, 116 of one run's 140 warnings. The tool count of each server is on an INFO prose line beside it. | The wake, from tool resolution. | No MCP server is active (`mcp/` is empty, or every server failed to load). |

### `wake continuing`

Another pass of the same wake, because work arrived while it ran.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `pass` | The pass number now starting. | The wake. | Never. |

### `wake end`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The wake. | Never. |
| `outcome` | `ok` (every reconcile returned, or the wake held for its outage notice: `wake skipped reason=outage_notice`), `error`, `deferred` (the router runs this wake again after the exit it makes, so it is not a failure: an outage exits `75` and another of the router's attempts follows, `BASECRADLE_WAKE_ATTEMPT` below `BASECRADLE_WAKE_ATTEMPTS`, matching the router's own `stage=wake outcome=deferred`, issue #957; or any other fault exits `1` and another of the router's quick tries inside the attempt follows, `BASECRADLE_WAKE_TRY` below `BASECRADLE_WAKE_TRIES`, basecradle-router#533, issue #962), or `stopped` (the wake received SIGTERM — the router's `stop-wake` — and settled what it held; it matches the router's own `stage=wake outcome=stopped`, and is not a failure: the fleet's `wake_failed` reads `outcome=error` only). An outage on the last attempt, a fault on the last try, and either on a wake run without the variables its exit asks, is `error`. | The wake. | Never. |
| `error` | The fault the wake ended on: its text, or its type when it has none. | The wake. | `outcome` is not `deferred`, or the wake returned deferred (a resume absorbed the outage, and the item's own lines say why). |
| `signal` | The signal that stopped the wake, without its `SIG` prefix: `TERM`. | The wake. | `outcome` is not `stopped`. |
| `turns` | Turns the engine ran. | The engine. | Never. |
| `steps` | Model steps used, as `used/budget`. | The engine. | Never. |
| `posted` | Messages the agent posted. `0` is legitimate: silence is an answer. | The wake. | Never. |
| `duration` | Common. | The wake. | Never. |
| `delivery` | Common. | The environment. | As Common. |

### `wake deferred`

An item left unsettled as the wake ends, waiting on a later wake.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `reason` | Why it waits, as a slug. | The wake. | Never. |

### `wake truncated_turn`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `delivery` | Common. | The environment. | As Common. |
| `reason` | `output_budget`. | The wake. | Never. |

### `wake stalled`

An item abandoned after its resumes failed `RESUME_CEILING` times, or a batch-mate abandoned with it.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `handle` | Common. | The wake. | A batch-mate's line. |
| `resumes` | Resumes attempted. | The wake. | A batch-mate's line. |
| `tool_calls` | Tool calls the stalled turn made. | The wake. | A batch-mate's line. |
| `note` | The uuid of the stall note posted. | The wake. | A batch-mate's line. |
| `reason` | `resume_ceiling` (the turn's resumes failed `RESUME_CEILING` times) or `batch_mate` (abandoned with the turn that carried it). | The wake. | Never. |
| `detail` | The BaseCradle Harness's sentence on how the last resume failed. | The wake. | A batch-mate's line. |

### `wake stopped`

An item a stopped wake held in flight, settled so no later wake resumes or re-drives it (issue #798). WARNING: deliberate and visible, never a page.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `messages`, `assets`, `webhook_events` or `tasks`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `handle` | Common. | The wake. | `reason=signal` (the stopping wake reads the claims, not the items). |
| `signal` | As on `wake end`. | The wake. | `reason=stop_note`. |
| `reason` | `signal` (the stopping wake settled it itself) or `stop_note` (a later wake found the turn ending on the stop note, the stopping wake having been unable to write the claim). | The wake. | Never. |

### `wake reported_failure`

A permanent, billing or outage model failure reported to the timeline (`_wake._report_provider_failure`, `_report.billing_onset_line`, `_wake.WakeAgent._gave_up`). NOC-alarmed on `kind=billing` only (*LLM Vendor Payment Failed*, basecradle-noc#317).

`kind=outage` (issue #951) is written once per outage per timeline, by the router's last attempt at a delivery (`BASECRADLE_WAKE_ATTEMPT` equal to `BASECRADLE_WAKE_ATTEMPTS`), and only when its notice posted: a temporary fault outlasted every in-call retry and the wake is giving up with its work pending. The same wake still writes `wake failed` when the fault propagated, and exits `75`. The marker holds the notice's own uuid (issue #957), so the wake the notice's delivery starts can tell it apart: on a timeline whose outage is announced, a wake that finds no peer item that no wake has tried (no message, asset or webhook event above the notice in uuid order, none past its kind's mark (or, with no mark yet, in the first wake's window) left unclaimed above the newest item a wake claimed in that stream, or in a stream where no listed item is claimed, and no activated task that no wake has claimed or recorded) does no model work, writes `wake skipped reason=outage_notice`, and exits `0`, so the notice starts no second chain of attempts. A marker with no uuid (written before #957), or a listing the platform will not give, attempts the work as before.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `kind` | `permanent`, `billing` or `outage`. | The wake. | Never. |
| `reason` | The failure's slug: `payload_too_large`, `context_length` or `out_of_funds`, and for an outage the brain's [fault slug](#fault-slugs) (`rate_limited`, `server_error`, `transport`, `timeout`, `invalid_response`, `truncated`). | The wake. | Never. |
| `provider` | Common. | The wake. | A probe line. |
| `item` | Common. | The wake. | A billing onset, or an outage (its notice names no item). |
| `timeline` | Common. | The wake. | A probe line. |
| `delivery` | Common. | The environment. | As Common. |
| `source` | Common. | `_log_grammar`. | Real traffic. |
| `agent` | Common. | `_log_grammar`. | Real traffic. |

### `wake billing_blocked`

The debounced repeat for every later wake an out-of-funds account blocks (`_report.billing_repeat_line`). NOC-alarmed.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `reason` | As on `wake reported_failure`. | The wake. | Never. |
| `provider` | Common. | The wake. | A probe line. |
| `timeline` | Common. | The wake. | A probe line. |
| `delivery` | Common. | The environment. | As Common. |
| `source` | Common. | `_log_grammar`. | Real traffic. |
| `agent` | Common. | `_log_grammar`. | Real traffic. |

### `wake billing_recovered`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The wake. | Never. |
| `delivery` | Common. | The environment. | As Common. |

### `wake skipped`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The entrypoint, or the wake. | Never. |
| `delivery` | Common. | The environment. | As Common. |
| `reason` | `timeline_deleted` (the entrypoint: the delivery's timeline is gone), or `outage_notice` (the wake: an outage was announced on this timeline and no peer item is there that no wake has tried, so the waiting work is not attempted, issue #957; see [`wake reported_failure`](#wake-reported_failure)). | The entrypoint, or the wake. | Never. |

### `wake failed`

A wake that ended on a fault. The entrypoint exits `75` (`EX_TEMPFAIL`) when that fault is a temporary provider fault that outlasted every in-call retry (an outage, issue #951), and `1` for every other. **An ending the router runs again writes no `wake failed`**, at any level: an outage another attempt follows (issue #957), and any other fault another quick try follows (issue #962). The wake was deferred, which its `wake end … outcome=deferred error=…` says, and for an outage the call's own `llm … outcome=failed` (WARNING) says why too. A wake whose setup failed writes no `wake end`, so on a try another follows it says its error in prose, at WARNING. It is never re-headed as `wake deferred`, the per-item line.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The entrypoint. | Never. |
| `error` | Common. | The entrypoint. | Never. |
| `delivery` | Common. | The environment. | As Common. |

### `degraded`

A turn that ended on the canned stuck note because even its reserve call failed.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The wake. | Never. |
| `reason` | `reserve_failed` (the reserve summary call raised) or `reserve_empty` (it wrote no text). | The wake. | Never. |
| `detail` | The engine's sentence on what failed. | The wake. | Never. |

### `claim refused`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `reason` | `covered`. | The wake. | Never. |

### `resuming`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `handle` | Common. | The wake. | Never. |
| `resume` | This resume's number, as `n/ceiling`. | The wake. | Never. |
| `reason` | `died_mid_tool_chain`. | The wake. | Never. |

### `dropped`

An item abandoned at ERROR. A drop is never silent.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `handle` | Common. | The wake. | Never. |
| `reason` | `compacted_away` (the turn that carried it was compacted out of the transcript), `context_length` (the resumed turn is over the ceiling and cannot be compacted), or `payload_too_large` (the resumed turn hit that permanent failure). | The wake. | Never. |
| `detail` | The BaseCradle Harness's sentence, with any vendor text in it. | The wake. | Never. |

### `re-driving`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `handle` | Common. | The wake. | Never. |
| `reason` | `died_before_model` (the wake died before the model saw the item) or `died_in_model_call` (it died inside the model call). | The wake. | Never. |

### `recovered`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `item` | Common. | The wake. | Never. |
| `kind` | `message` or `task`. | The wake. | Never. |
| `timeline` | Common. | The wake. | Never. |
| `handle` | Common. | The wake. | Never. |
| `action` | What recovery did: `turn-completed`. | The wake. | Never. |

### `Wake breaker TRIPPED`

The cross-wake circuit breaker's trip (`_breaker.breaker_tripped_line`). NOC-alarmed; its fields mirror the router's own trip line.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The breaker. | A probe line, which carries only `source` and `agent`. |
| `count` | Wakes counted in the window. | The breaker. | A probe line, which carries only `source` and `agent`. |
| `threshold` | Common: the wake count that trips. | The breaker. | A probe line, which carries only `source` and `agent`. |
| `window` | The counting window, seconds. | The breaker. | A probe line, which carries only `source` and `agent`. |
| `cooldown` | The configured cooldown, seconds. | The breaker. | A probe line, which carries only `source` and `agent`. |
| `hold` | How long this wake will hold, seconds. | The breaker. | A probe line, which carries only `source` and `agent`. |
| `source` | Common. | `_log_grammar`. | Real traffic. |
| `agent` | Common. | `_log_grammar`. | Real traffic. |

### `Wake breaker RESET`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The breaker. | Never. |
| `held` | Common. | The breaker. | Never. |

## Speech

### `unspoken`

**The agent's narration that reached no timeline** (`_observability.log_unspoken`). The one field that is never truncated, because this line is the only place the text exists.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The wake. | Never. |
| `kind` | `narration`, `reserve` (the step-cap report the model wrote for its next turn), or `stuck` (the canned note). | The wake. | Never. |
| `chars` | Common. | The wake. | Never. |
| `text` | The narration in full: flattened, quoted, never cut. | The wake. | Never. |

### `posted`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `message` | The uuid of the message posted. | The poster. | Never. |
| `timeline` | Common. | The poster. | Never. |
| `kind` | Who posted: `tool` (the agent, through the `messages` tool) or one of the BaseCradle Harness's own sanctioned posts: `failure-report`, `stall-note`. | The poster. | Never. |
| `chars` | Common. | The poster. | Never. |

### `post failed`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The poster. | Never. |
| `kind` | As on `posted`. | The poster. | Never. |
| `error` | Common. | The poster. | Never. |

### `publish refused`

One WARNING per publish refused because it carried the exact value of a credential the process holds (`_publish.refuse_secrets`, issue #1087). Nothing was sent. The run's `tool end` line says the same with `reason=publish_refused`, except for a file saved from code execution, which no tool call made. No field here, or on any line, carries the value.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `tool` | What refused: `messages`, `tasks`, `send_direct_message_to_origin`, `upload` (every file, whichever tool made it), or the MCP tool's name as the agent knows it (`mail__send_email`). | `refuse_secrets`, from the place that publishes. | Never. |
| `credential` | The credential's name: the environment variable, or the `env` or `headers` entry of an MCP server file. `an unnamed credential` when whatever holds it gave it no name, which only a credential handed in by library code can do. | `refuse_secrets`. | Never. |

## Perception

### `media described for a model with no vision`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `subject` | As on `llm end`. | The engine. | Never. |
| `describer` | The describer's model id. | The engine. | Never. |
| `model` | The brain's model. | The engine. | Never. |

### `view image withheld from a model with no vision`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `images` | The withheld images' names. | The engine. | Never. |
| `model` | The brain's model. | The engine. | Never. |
| `reason` | `no_image_input`. | The engine. | Never. |

### `watch video withheld from the model`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `video` | The withheld clip's name. | The engine. | Never. |
| `model` | The brain's model. | The engine. | Never. |
| `reason` | `no_image_input` (the model takes no image input) or `undecodable_video` (its frames would not decode). | The engine. | Never. |
| `detail` | The decoder's account of the failure. | The engine. | `reason=no_image_input`. |

### `image degraded to text`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `timeline` | Common. | The wake. | Never. |
| `asset` | The uuid of the posted asset. | The wake. | Never. |
| `filename` | The asset's file name. | The wake. | Never. |
| `model` | The brain's model. | The wake. | Never. |
| `reason` | `no_vision_input`. | The wake. | Never. |

## Context

### `context attribution`

What the request the model is about to read is made of, in characters, summing exactly to `total` (`_attribution.attribute`). Measurements only, no verdict.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `unit` | `chars`. | `_attribution`. | Never. |
| `session` | The session's channel key the line measured. | `_attribution`. | The caller named none. |
| `total` | Every section below, summed. | `_attribution`. | Never. |
| `messages` | Messages in the transcript. | `_attribution`. | Never. |
| `tools` | Characters of the tool schemas. | `_attribution`. | Never. |
| `tools_count` | Tools offered. | `_attribution`. | Never. |
| `brief` | Characters of the operating brief. | `_attribution`. | Never. |
| `brief_*` | Characters of one named part of the brief. | `_brief.brief_section_sizes`. | A caller that composed no brief. |
| `history` | Characters of the transcript. | `_attribution`. | Never. |
| `history_*` | Characters of one transcript section (`charter`, `summary`, `steps`, `user`, `assistant`, `tool`, `server_tools`, `other`). | `_attribution`. | Never. |
| `images` | Characters the images cost. | `_attribution`. | Never. |

### `context limit`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `limit` | Common. | `ContextBudget`. | Never. |
| `limit_source` | Where the ceiling came from: `env`, `adapter`, `default`. | `ContextBudget`. | Never. |
| `compact_at` | The token count compaction triggers at. | `ContextBudget`. | Never. |

### `context compact`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `tokens_in` | As on `llm end`: the provider's own count that triggered compaction. | `_context`. | `emergency=yes` — the provider rejected the context, so there is no count. |
| `limit` | Common. | `_context`. | Never. |
| `limit_source` | As on `context limit`. | `_context`. | Never. |
| `threshold` | Common: the token count compaction triggers at. | `_context`. | Never. |
| `messages` | Messages, as `before→after`. | `_context`. | Never. |
| `chars` | Characters, as `before→after`. | `_context`. | Never. |
| `summarized` | Messages folded into the summary. | `_context`. | Never. |
| `emergency` | `yes` when compaction ran because the provider rejected the context. | `_context`. | An ordinary compaction. |

## Memory

### `memory`

One line per memory-system operation other than a retrieval's report, which is `memory recall` (`_wake`, `_mempalace`, `_mempalace_provider`). The wake writes its own `op=recall` and `op=observe` guard lines here when the provider's hook fails, and an INFO `op=observe result=skipped reason=marked` line for a marked real wake it did not hand to memory (issue #950).

The MemPalace adapter selected by `mempalace` (issue #1011) writes **one `op=observe` line for every exchange its door decides on**: filed (INFO, no `result`), not filed because it was already filed or was a near-copy of a recurring task's last filed reply (INFO, `result=skipped`), left unfiled because the palace stayed locked past the retry (INFO, `result=busy`; the next wake files it), or not filed because of any other error, which is never retried (WARNING, `result=failed` with the error's class). A reply cut off at its output budget is **held** (INFO, `result=held reason=cut_off`): recorded, not filed, until the resume that finishes the turn completes it, which files it once, whole (an ordinary filed line); a second exchange of the turn that is not a resume (the peer's half a stall hands memory) writes the same held line and adds nothing. A held reply nothing can resume any more is filed at a wake's start with its marker line (`reason=no_resume` on the filed line). At the start of a wake that found records left unfiled, one `op=refile` line counts what happened to them.

```text
INFO memory op=observe provider=mempalace timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2 pieces=1 attempts=1
INFO memory op=observe provider=mempalace result=skipped reason=near_copy timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2
INFO memory op=observe provider=mempalace result=busy timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2 pieces=2 attempts=6
INFO memory op=observe provider=mempalace result=held reason=cut_off timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2
INFO memory op=observe provider=mempalace reason=no_resume timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2 pieces=1 attempts=1
INFO memory op=refile provider=mempalace records=2 filed=2 skipped=0 busy=0 failed=0 unreadable=0 left=0 held=0 near_copy=0
```

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `op` | The operation: `recall`, `observe`, `search`, `palace-binding`, `refile` (the records a wake found unfiled, filed at its start). | The caller. | Never. |
| `result` | How it ended, where it did not simply succeed: `failed`, `skipped`, `unfile_failed`, `busy` (the palace stayed locked past the retry; the record is left unfiled for the next wake), `held` (a reply cut off at its output budget, recorded and not filed while a resume can still finish it, issue #1011). | The caller. | The operation succeeded. |
| `provider` | Common: the memory software. | The caller. | The wake's own guard line, which does not know it; `op=palace-binding`. |
| `surface` | As on `llm end`. | `_mempalace`. | Not a search. |
| `reason` | Why, as a slug: `marked` (a wake the NOC marked with a verified `BCNOC2`, not handed to memory); `already_filed` (a drawer of this exchange is in the palace already, filed under its name or by the previous adapter, issue #1011); `near_copy` (a recurring task's reply that is a near-copy of the last one filed for that task, issue #1011); `cut_off` (on `result=held`: the reply stopped at its output budget); `no_resume` (on a filed line: a held reply filed with its marker line, because nothing can resume its turn any more); the MemPalace adapters' own slugs. | `_mempalace`, `_mempalace_provider`; the wake, for `marked`. | Nothing to explain. |
| `keys` | The field names of an error envelope upstream returned. | `_mempalace`. | Not that failure. |
| `type` | The type of an answer that was not a mapping. | `_mempalace`. | Not that failure. |
| `palace` | The palace path bound. | `_mempalace`. | Not a binding. |
| `config` | The MemPalace config file path. | `_mempalace`. | Not a binding. |
| `timeline` | Common. | The wake, on `reason=marked`; `_mempalace_provider`, on `op=observe`. | Any other line, or an exchange on no timeline. |
| `chars` | Common. | The wake. | Not the wake's guard line. |
| `pieces` | How many drawers the exchange is filed as. | `_mempalace_provider`, on `op=observe`. | The exchange was skipped before it was cut. |
| `attempts` | How many times the filing was tried: 1, or up to 6 when the palace's lock refused it. | `_mempalace_provider`, on `op=observe`. | The exchange was skipped at the door. |
| `error` | Common: the class of the error a filing failed on. | `_mempalace_provider`, on `result=failed`. | Any other result. |
| `records` | Records found unfiled at the start of the wake. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `filed` | Of those, filed now. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `skipped` | Of those, found already filed. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `busy` | Of those, refused by the palace's lock past the retry. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `failed` | Of those, not filed for any other error. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `unreadable` | Of those, whose record could not be read: its marker is kept. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `left` | Of those, not tried this wake, because the palace was busy. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `held` | Of those, replies cut off at their output budget whose turn can still be resumed: kept unfiled. | `_mempalace_provider`, on `op=refile`. | Any other op. |
| `near_copy` | Of those, held task replies nothing can resume any more that the door rule set aside as near-copies of the task's last filed reply: never filed. | `_mempalace_provider`, on `op=refile`. | Any other op. |

### `memory recall`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | Common. | `_mempalace`. | Never. |
| `surface` | As on `llm end`. | `_mempalace`. | Never. |
| `rerank` | `on` or `off`. | `_mempalace`. | Never. |
| `pool` | Candidates asked for. | `_mempalace`. | Never. |
| `fetched` | Candidates the search returned, when not `pool`. | `_mempalace`. | Equal to `pool`. |
| `injected` | Memories put in front of the model. | `_mempalace`. | Never. |
| `duration` | Common. | `_mempalace`. | Never. |
| `chars` | Common. | `_mempalace`. | Never. |
| `max_distance` | The distance threshold the search passed. | `_mempalace`. | The search passed none. |
| `sentinels` | Sentinel drawers filtered out. | `_mempalace`. | None. |
| `excluded` | Drawers this wake filed from its seeded backlog, kept out of the recall. | `_mempalace`. | None. |

### `memory threshold`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | Common. | `_mempalace`. | Never. |
| `max_distance` | `off`, or the threshold in use. | `_mempalace`. | Never. |
| `reason` | Why, as a slug. | `_mempalace`. | Never. |

## Accounts

### `key spend`

**What the brain's own key has been billed, as its vendor states it, once per wake** (`_key_spend`, issue #868). The fleet reconciles each agent's logged `cost=` against what its vendor billed (basecradle-noc#1365). An account's balance cannot separate one agent from another when several share an account, so the per-agent billed figure is the calling key's cumulative spend. It is read with the brain's `AI_API_KEY` from every vendor that states one: refuseless (`GET /credits` → `key_spent`, `key_spent_since`, `updated_at`) and OpenRouter (`GET /key` → `data.usage`, to the vendor's own precision). Any other brain writes no line.

The line is the last of a wake's work, so every call of the wake has settled and the next record is `wake end`. A wake that failed or was stopped before it writes none (the next wake's figure is cumulative), and a stop that lands during the read ends the wake as any stop does. A read that produced no figure is a WARNING on this same head, with `outcome=error` and its slug, never silence, so a consumer can tell "no figure this wake, because X" from "the read never ran". The read never holds or fails the wake: it is held to a ten-second deadline on the whole attempt (five to connect plus five to answer, summed by `_deadline` and checked as each part of the answer arrives, so a vendor trickling bytes overruns it by at most one idle interval), a figure longer than 32 characters is `invalid_response` rather than a value the 240-character bound would cut, and anything it did not foresee is `reason=exception`. The key, the URL and the vendor's body never reach the line.

```text
INFO key spend provider=refuseless outcome=ok spent=0.001405 as_of=2026-11-10T21:12:05Z timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2
INFO key spend provider=openrouter outcome=ok spent=1.047832516 timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2
WARNING key spend provider=refuseless outcome=error reason=rate_limited timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2
```

Only five of the fleet's BaseCradle Harness agents have a brain that writes this head, so the NOC cannot watch it off live traffic; the log-grammar probe renders it on every agent instead (`basecradle-harness-log-grammar key_spend`, issue #871), through the same two renderers (`_key_spend.key_spend_line`, `key_spend_error_line`), under its own identifier, at INFO, led by `PROBE` and stamped `source=probe`. Its `provider`, `reason` and figures are synthetic, and it carries no `timeline`:

```text
INFO PROBE key spend provider=log_grammar_probe outcome=ok spent=0 source=probe agent=jt
INFO PROBE key spend provider=log_grammar_probe outcome=ok spent=0 since=1970-01-01T00:00:00Z source=probe agent=jt
INFO PROBE key spend provider=log_grammar_probe outcome=error reason=log_grammar_probe source=probe agent=jt
```

A consumer of the figure reads it per agent, so it must block-list `source=probe` as the alarms do, or a probe's `spent=0` reads as the agent's reading.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `provider` | Common: the brain's vendor, whose key was read; `log_grammar_probe` on a probe line, which read no key. | `_key_spend`. | Never. |
| `outcome` | `ok` (the figure was read) or `error` (it was not). | `_key_spend`. | Never. |
| `reason` | Why there is no figure, as a slug: the Fault Slugs a balance read can meet (`config:missing_api_key`, `config:auth`, `config:base_url`, `config:billing`, `config:model_not_found`, `payload_too_large`, `rate_limited`, `timeout`, `transport`, `server_error`, `api_error`, `invalid_response`, `provider_error`), **`not_reported`** (the vendor answered and stated no figure for the key), or `exception`; `log_grammar_probe` on a probe line. | `_key_spend`. | `outcome=ok`. |
| `spent` | US dollars the key has been billed, **cumulative**, exactly as the vendor states it, in plain fixed-point. It is never `cost`: *Spend by Provider* sums every `cost=` on any head, and a cumulative figure there would be counted again on every wake. A consumer diffs it across wakes. | `_key_spend`. | `outcome=error`. |
| `since` | When the vendor's counter started, so a reset or rebase reads as a break in the series and never as negative spend. | `_key_spend`. | `outcome=error`; the vendor states `null` (refuseless: the counter runs from the key's creation) or no start at all (OpenRouter). |
| `as_of` | When the vendor read the figure (refuseless's `updated_at`). | `_key_spend`. | `outcome=error`; the vendor states no such moment (OpenRouter), in which case the record's own journal timestamp is the read. |
| `timeline` | Common. | The wake. | A probe line. |
| `delivery` | Common. | The environment. | As Common. |
| `source` | Common. | `_log_grammar`. | Real traffic. |
| `agent` | Common. | `_log_grammar`. | Real traffic. |

## Maintenance

These are written by the console scripts, not by a wake.

### `cleanup blocked`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `path` | The path the sweep could not remove. | `_cleanup`. | Never. |
| `error` | Common. | `_cleanup`. | Never. |

### `cleanup failed`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `error` | Common. | `_cleanup`. | Never. |

### `palace scrub`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `palace` | The palace path. | `_scrub`. | Never. |
| `mode` | `apply` or `dry-run`. | `_scrub`. | Never. |
| `drawers` | Drawers in the palace. | `_scrub`. | Never. |
| `scrub` | Drawers the report would delete. | `_scrub`. | Never. |
| `held_files` | Source files held back whole because not every drawer was scaffolding. | `_scrub`. | Never. |
| `review` | Drawers flagged for a human to read. | `_scrub`. | Never. |
| `deleted` | Drawers deleted. | `_scrub`. | `mode=dry-run`. |
| `files_removed` | Conversation files removed. | `_scrub`. | `mode=dry-run`. |
| `after` | Drawers left. | `_scrub`. | Never. |

### `palace scrub failed`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `error` | Common. | `_scrub`. | Never. |

### `scrub`

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `op` | `unlink`. | `_scrub`. | Never. |
| `path` | The path. | `_scrub`. | Never. |
| `error` | Common. | `_scrub`. | Never. |

### `palace prune`

Written by `basecradle-harness-prune-palace` (issue #973), one line per run. Counts, ids and the plan hash only: never drawer text.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `palace` | The palace path. | `_prune`. | Never. |
| `mode` | `dry-run`, `apply`, `restore` or `discard`. | `_prune`. | Never. |
| `drawers` | Drawers in the palace, registry rows excluded. | `_prune`. | `mode` is not `dry-run`. |
| `exchanges` | Exchange files with drawers, read. | `_prune`. | `mode` is not `dry-run`. |
| `candidates` | Exchanges that pass the rule's first two clauses. | `_prune`. | `mode` is not `dry-run`. |
| `groups` | Groups offered. | `_prune`. | `mode` is not `dry-run`. |
| `members` | Exchanges in those groups. | `_prune`. | `mode` is not `dry-run`. |
| `copies` | Exchanges a default yes to every group would remove. | `_prune`. | `mode` is not `dry-run`. |
| `exceptions` | Members held back as exceptions. | `_prune`. | `mode` is not `dry-run`. |
| `plan` | The plan hash. | `_prune`. | `mode` is `restore` or `discard`. |
| `backups` | Backups kept from earlier applies. | `_prune`. | `mode` is not `dry-run`. |
| `accepted` | The group ids the agent accepted, which the apply carried out. | `_prune`. | `mode` is not `apply`. |
| `files_removed` | Exchange files removed. | `_prune`. | `mode` is not `apply`. |
| `drawers_deleted` | Drawers deleted with them. | `_prune`. | `mode` is not `apply`. |
| `skipped` | On an apply, planned files skipped because they no longer match the plan; on a restore, files and drawers left because they are already in the store. | `_prune`. | `mode` is `dry-run` or `discard`. |
| `files_restored` | Exchange files a restore put back. | `_prune`. | `mode` is not `restore`. |
| `drawers_restored` | Drawers a restore put back. | `_prune`. | `mode` is not `restore`. |
| `backup` | The backup's name: the one the apply wrote, or the one restored or discarded. | `_prune`. | `mode=dry-run`, or an apply that removed nothing. |

### `palace prune failed`

A refusal or an error; the run changed nothing in the store.

| Field | Meaning | Filled By | Absent When |
|---|---|---|---|
| `palace` | The palace path. | `_prune`. | It could not be resolved. |
| `error` | Common. | `_prune`. | Never. |

## Prose Lines

Everything that is not a structured line is **prose**: an operator's note in a sentence (`No published rate for …`, `Anthropic's prompt cache needs …`), the engine's `step n/max: … (1.23s)` ledger, a startup notice. Prose is legitimate and is not part of this contract's vocabulary, under one rule: **a fact a dashboard needs never lives only in prose.** A refusal, a server-tool failure, an unpriced charge — anything a vendor comparison would count — has a structured head here. Prose may restate it for a human; it may never be its only record.

### One Line, Opened by the BaseCradle Harness

**Every record is one line, and its start is the BaseCradle Harness's own words** (issue #912, basecradle#868). The fleet recognises a head where the head stands — the record's start, after the severity (basecradle-noc#1518) — and journald starts a record at every newline of a wake's one stdout+stderr stream, so whatever controls a record's start could write a line indistinguishable from this contract's. The formatter every command logs through (`_observability.OneLineFormatter`) holds the line, and a wake holds its descriptors too (`_journal`). None of it adds a head or a field: each rendering below is prose.

| Record | How It Reads |
|---|---|
| A BaseCradle Harness prose line with a foreign argument | The argument by the value rule, unbounded: flattened, and quoted when it holds a space, an `=` or a `"` (`WARNING Memory provider observe() failed: "connection reset by peer"`). Only what the BaseCradle Harness composed is interpolated as written — a head, a `kv` rendering, a whole structured line (`_observability.Rendered`) — and a number; a bare token (a model slug, a uuid) reads as it did. |
| The step ledger | Its action quoted, because a tool name is whatever the model emitted: `step 1/24: "tools=survey" (0.03s)`. |
| A traceback or a stack | One quoted string at the line's end: `WARNING Memory provider observe() failed; continuing. "Traceback (most recent call last): … ValueError: …"`. |
| Another library's record | Its logger's name, then its whole message quoted: `WARNING openai._base_client: "Retrying request to /responses in 0.4 seconds"`. A logger name that is not one token (`[A-Za-z0-9_.:-]+`) is quoted too. |
| A line anything else wrote to a wake's stdout or stderr | Read off the descriptor into a record of its own: `INFO stdout: "…"`, `WARNING stderr: "…"`. A child process's output, a C library's, a block-buffered `print`. An unfinished line waits for its newline or the wake's end, and is then a whole record; it is never the start of another record. |
| An exception nothing caught, in a wake | `ERROR The wake raised an exception nothing caught. "Traceback …"`; in another thread, `ERROR Thread <name> raised an exception nothing caught. "…"`. A `KeyboardInterrupt` keeps Python's own report, which only a person at a terminal sees. |
| A record the handler cannot write | `ERROR A log record could not be written. "…"`, one line on the handler's own stream (`_observability.JournalHandler`), never Python's multi-line report to `sys.stderr`, which in a wake is the pipe the handler's own reader drains. |
| A record longer than 32 KiB | Split by the formatter, under journald's `LineMax` (48K by default): the first record keeps its own head, closed with a `"` when the cut fell inside a quoted value, and each continuation reads `continued 2/3: "…"` in the same severity. A cut never falls inside a `[A-Za-z0-9_-]` run unless that run is half the budget long. Measured in UTF-8 bytes, a lone surrogate counted as the `\udXXX` the stream writes for it. An unspoken narration, a long traceback and a long output line are what reach it. |

Three residuals are stated. An output line can land a few milliseconds out of order with the BaseCradle Harness's records, because each descriptor is read on its own thread. A write after the wake (interpreter shutdown) goes out raw. It follows `wake end`, so the only record it could be glued to is a crash report written after it. A descendant that outlives the wake keeps its pipes open, so the wake waits one second in all for the readers and then exits without them. An output line takes its descriptor's level, so `HARNESS_LOG_LEVEL` governs it like any other record.

## Probe Lines

A line manufactured by the fleet's own instrumentation (`basecradle-harness-log-grammar`) renders the production grammar through the production function, prefixed by a bare `PROBE` token and stamped `source=probe agent=<slug>`, under its own journald identifier. It carries no field that is a witness parent for another NOC column (no `provider=`). See `_log_grammar`.

## Known Violations

Where today's emission departs from the target above. The conformance test reads this table: a `field` or `head` witness allows exactly that vocabulary outside the contract, and every row must still be true — a row whose violation has disappeared **fails the build until it is struck from this table**, so the table is always exactly today's departures. Witness forms, each true exactly while its departure stands:

- `head <head>: <fields>` — a head outside the contract, allowed with exactly those fields.
- `field <head>.<field>` — a field outside the contract on that head; with `@<adapter>` it is allowed only from that adapter (`_<adapter>.py`, and that adapter's rendered lines).
- `prose <file> "<text>"` — a fact still recorded only as prose: the text at that site, quoted exactly as the source spells it; with `until <head>` (or `until <head>.<field>`) the row is also over once its structured replacement is emitted, whether or not a sentence restating it stays. With `until <head>.<field>=<value>` the replacement is a line carrying that value, which only a rendered line can show — so one head may replace several gaps (`cost unpriced`, by its `charge` field), each row over only when its own charge is emitted.
- `reason-prose <head>` — a `reason=` on that head that the scan reads as a sentence, an f-string or an exception's text, following a variable to its assignments and a parameter to the calls that fill it.
- `unescaped <head>` — a structured line spelled as a `%`-format string rather than built through `kv`, so its values are never flattened, bounded or quoted.
- `test` — a behavioral check the test runs by this row's ID.

A prose line that carries a field the NOC extracts off every line (`provider=`, `source=`) feeds a column whatever its head, so the test also fails on any such prose that no `prose` row names.

The slices are the issues that remove each row: **slice 2 — tools** ([#758](https://github.com/basecradle/basecradle-harness/issues/758), whose rows T1–T9 are struck), **slice 3 — fields** ([#759](https://github.com/basecradle/basecradle-harness/issues/759), whose rows F1–F36 are struck). Issue [#782](https://github.com/basecradle/basecradle-harness/issues/782) retired the `llm retry` and `llm refused` heads into `llm`'s `outcome`, and gave the brain's final failure a line. Issue [#796](https://github.com/basecradle/basecradle-harness/issues/796) struck S1, found when issue #786 stated the fault-slug table: a bare `402` is `config:billing` on every adapter. No departure stands today.

| ID | Violation | Witness | Removed By |
|---|---|---|---|

### Outside This Repository

The NOC's Steel browser launcher writes its own `browser provider=` head. Its per-session spend line retires into the [`charge`](#charge) line (@origin, 2026-11-01: a session is billed by the time it runs, not per tool use, so it is not a `tool end` line); its lifecycle lines stay on a NOC-only head that no column reads. It is not emitted here, so it is not witnessed here; the launcher's move is basecradle-noc#1153's. A cost shortfall is stated on the `charge` line's own `outcome` (issue #822), so the launcher's `session.ended` companion is detail, never a second verdict a chart reads. Slice 2 carried the rest to the NOC through the capital, together with the NOC columns that read what this repository retired in slice 2 (*Tool Cost* off `media`/`browser`; `web_search_requests`, `web_fetch_requests`, `code_execution_requests` off `llm`), which read the `tool end` line instead.

The Claude Code builders' model calls and tool uses reach this contract through the router's stream translator (basecradle-router `src/basecradle_router/claude_stream.py`), which writes the four heads from Claude Code's own stream. A call that ended with no answer (Claude Code's final failure, after its own retries) is `llm end … outcome=failed reason=<slug>` with no tokens, its slug read off the status by [Fault Slugs](#fault-slugs), and Claude Code's auxiliary calls are the closing `purpose=helper` remainder, with no `kind`. The router wakes a builder on GitHub, so its lines carry no `timeline`, `delivery` or `step`. Its failed calls are WARNING.

## Where a Signal Lives

@origin, 2026-11-02 (the telemetry audit, basecradle#726, ruling 2): **every meaningful signal has one of two homes.**

- **A chart, with its alert,** for the aggregate somebody watches.
- **The log stream,** for the per-event detail somebody reads to troubleshoot. The fleet server's logs are where you look when an agent breaks.

"It doesn't fit a chart" never means "drop it". It means "log it". Detail specific to one producer that does not generalize into a shared chart still belongs in the stream, keyed by agent. So nothing operationally meaningful is ever deliberately left out: a signal is charted, or it is logged.

## Changing the Contract

The contract changes before the code does, never after. A change is one pull request that edits this page, the emitters, and the Known Violations table together, and it moves every adapter whose vendor has the datum — never one vendor at a time. A new field or head is a design decision about the whole fleet's telemetry: it is raised `needs-capital` first, and lands only once decided. Anything the NOC extracts is coordinated with the NOC through the capital in the same arc, so that no column goes dark.
