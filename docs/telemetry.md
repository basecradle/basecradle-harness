# The BaseCradle Harness's Log Lines

Every line the BaseCradle Harness writes follows the fleet's telemetry contract, [`telemetry/contract.md`](../telemetry/contract.md): the shape of a line, what each field means, the lines two or more products use, and how that page is kept true. The file is a byte-identical copy of the capital's, with [`conformance.json`](../telemetry/conformance.json) beside it, and neither is ever edited here.

This page holds what is the BaseCradle Harness's alone: how it writes a line, the fields it adds to the lines it shares, and the lines only it uses. It never restates a rule of the contract; it names the section where the rule lives.

`tests/test_telemetry_contract.py` holds the code to both pages. The build fails when:

- a shared line the BaseCradle Harness writes is not a row naming it under [Who Uses Each Line](../telemetry/contract.md#who-uses-each-line), or such a row names a line it no longer writes;
- a line only the BaseCradle Harness uses is not on this page, or takes a name from the contract;
- a field on a line is on neither page;
- `_observability.kv` renders a case of `conformance.json` to any other bytes.

## How It Writes a Line

- **Every value goes through `kv`** (`_observability`), which renders it by [Values](../telemetry/contract.md#values). The BaseCradle Harness bounds every value at 240 characters, its own words included, except `unspoken`'s `text`. A structured line spelled as a format string instead fails the test.
- **The work context is stamped, never passed.** The lines about a model call and a tool use take `timeline`, `delivery`, `step` and `source` from where the work runs, and an unpriced charge's takes all of them but `step`: `in_wake` sets the timeline and the router's delivery id (`BASECRADLE_DELIVERY_ID`), `at_step` the engine step, and `health_check` the source. Work outside a wake carries no `timeline` or `delivery`; work outside the engine's step loop (a Turn-0 recall, the reserve summary, the re-issue of an interrupted create) carries no `step`.
- **Two commands are health checks** ([Health Checks](../telemetry/contract.md#health-checks)). Inside `health_check`, `kv` ends every structured line that names no `source` of its own with `source=health_check`. `basecradle-harness-brain-check` runs whole inside it. `basecradle-harness-palace-check --end-to-end` runs each rerank call inside it, and those calls' `llm start` and `llm end` reach stderr at `INFO`, severity first, while the rest of the sample keeps its `WARNING` floor. A wake never writes `source=health_check`.
- **An MCP server is told where it works.** A server the wake starts receives the wake's timeline as `BASECRADLE_TIMELINE`, beside the `BASECRADLE_DELIVERY_ID` it inherits, so a server that bills by the time it runs can name both on its own lines ([Spend and Timelines](../telemetry/contract.md#spend-and-timelines)). A value its `mcp/<name>.json` sets for itself wins.
- **Identifiers** ([Fields](../telemetry/contract.md#fields)). `call` is one counter for the process, and so for the wake, minted by `_observability.new_call` for both heads; join on it within one wake, never across wakes. An MCP tool's `name` is the server's name from the agent's configuration and the tool's own, sanitized and cut to the grammar by `_mcp.mcp_tool_name`, with the server's case kept; `wake start`'s `mcp_servers` names each server the same way. A configured `provider` outside the slug grammar is refused wherever the configuration is read (`_basecradle.normalize_provider`), never folded. A person reads a slug by `_report._PROVIDER_LABELS`, which spells each one as [Provider Names](../telemetry/contract.md#provider-names) does; a generic vendor has no entry and reads as its slug.
- **Probes** ([Probes](../telemetry/contract.md#probes)). `basecradle-harness-log-grammar` renders the lines the NOC's alarms read through the functions that write the real ones, led by a `PROBE` token, stamped `source=probe agent=<slug>`, under a journald identifier of its own. A probe line carries no `timeline` and no `provider`, except `key spend`'s, whose `provider` is `log_grammar_probe`.
- **Starts and ends** ([Starts and Ends](../telemetry/contract.md#starts-and-ends)). A model-call attempt runs inside `_observability.llm_attempt` and a tool use inside `_observability.tool_use`; each writes its end on every way out, a stop included (`reason=stopped`). A stop that lands after an attempt's request returned and before its line was written leaves the start open, as a kill does. A tool the vendor ran inside a model call, a call the engine refused before running it, and a second model refused for its configuration end alone.
- **Colors** ([Colors](../telemetry/contract.md#colors)). A non-empty `NO_COLOR` turns every line plain. The BaseCradle Harness colors these heads of its own:

| Tier | Heads |
|---|---|
| Success | `wake start`, `wake continuing`, `wake billing_recovered`, `Wake breaker RESET`, `palace scrub` (an apply that found nothing to remove), `palace prune` (a dry run that offered no group, an apply or a restore that skipped nothing, a discard) |
| Bookend | `wake end` |
| Warning | `wake skipped`, `wake deferred`, `wake truncated_turn`, `wake stalled`, `wake billing_blocked`, `degraded`, `Wake breaker TRIPPED`, `palace scrub` (a dry run), `palace prune` (a dry run that offers a group, an apply or a restore that skipped something) |
| Operator's Choice | `wake stopped` |
| Failure | `wake failed`, `wake reported_failure`, `post failed`, `cleanup failed`, `cleanup blocked`, `palace scrub failed`, `palace prune failed`, `palace scrub` (an apply that removed what the BaseCradle Harness mined) |

### One Line, Opened by the BaseCradle Harness

Every command logs through `_observability.OneLineFormatter`, and a wake also holds its own stdout and stderr (`_journal`), so no text the BaseCradle Harness did not write can start a record ([The Line](../telemetry/contract.md#the-line)). Each rendering below is prose:

| Record | How It Reads |
|---|---|
| A prose line with a foreign argument | The argument flattened, and quoted when it holds a space, an `=` or a `"`, never bounded: `WARNING Memory provider observe() failed: "connection reset by peer"`. Only what the BaseCradle Harness composed (a head, a `kv` rendering, a whole structured line, wrapped in `_observability.Rendered`) and a number are written as they are. |
| The step ledger | Its action quoted, because a tool name is whatever the model wrote: `step 1/24: "tools=survey" (0.03s)`. |
| A traceback | One quoted string at the line's end: `WARNING Memory provider observe() failed; continuing. "Traceback (most recent call last): … ValueError: …"`. |
| Another library's record | Its logger's name, then its message quoted: `WARNING openai._base_client: "Retrying request to /responses in 0.4 seconds"`. A logger name that is not one token is quoted too. |
| Anything else a wake's stdout or stderr receives | A record of its own, `INFO stdout: "…"` or `WARNING stderr: "…"`: a child process's output, a C library's, a buffered `print`. An unfinished line waits for its newline or the wake's end. |
| An exception nothing caught, in a wake | `ERROR The wake raised an exception nothing caught. "Traceback …"`, or `ERROR Thread <name> raised an exception nothing caught. "…"`. |
| A record the handler cannot write | `ERROR A log record could not be written. "…"`, one line on the handler's own stream. |
| A record longer than 32 KiB | Split under journald's `LineMax`: the first record keeps its head, each continuation reads `continued 2/3: "…"` at the same severity, and a cut never falls inside a `[A-Za-z0-9_-]` run unless that run is half the budget long. |

Three things are not held. An output line can land a few milliseconds out of order with the BaseCradle Harness's own records, because each descriptor is read on its own thread. A write after the wake (interpreter shutdown) goes out raw, after `wake end`. A descendant that outlives the wake keeps its pipes open, so the wake waits one second for the readers and exits without them.

## Lines It Shares

What the BaseCradle Harness adds to the lines in [Who Uses Each Line](../telemetry/contract.md#who-uses-each-line) that name it, and how it fills what the contract asks for. A shared line not listed here carries exactly the fields its contract section names.

### `llm end`

- **`purpose` and `kind`.** `main` is the brain's own turn and its compaction summaries. `memory` is the reranker (`kind=rerank`). `helper` is the blind-model describer (`image.describe`, `video.describe`) and Google's grounded search (`search.grounding`).
- **`cost`** is the vendor's where it states one (OpenRouter's `usage.cost`, xAI's ticks), and otherwise computed from the rate tables in [`prices.md`](prices.md) or from refuseless's live price list, with `cost_basis=computed`. A call billed with no price carries `cost_gap`, the reason its [`cost unpriced`](#cost-unpriced) line names.
- **An all-zero usage block is no usage.** Its tokens and a zero `cost` are left out; a non-zero `cost` stated beside it stays.
- **`attempt`** is `_retry.Retry`'s count, `1/1` on a compaction summary, which is never retried.
- **An answer the BaseCradle Harness could not read** writes its billed `fallback` line only when the vendor stated usage, named a charge or said it stopped at the output cap; otherwise it was a vendor's error in place of an answer, and the attempt's one line is `retrying` or `failed`, `reason=invalid_response`, with the vendor's code and message as `detail`. An answer stopped at the output cap is `truncated` on both lines, never `invalid_response`.
- **Severity.** A `failed` line is `ERROR` in the two cases [Outcomes](../telemetry/contract.md#outcomes) names: a brain call the engine gave up on after its retries, unless the router's next attempt follows (then `WARNING`, because the wake exits `75` and is tried again), and a second model's first `config:` failure in a wake (a repeat in the same wake is `DEBUG`). A give-up the engine catches itself, the reserve summary's, stays `ERROR` on every attempt, and so does a resume's timeout on the BaseCradle Harness's own budget.
- **Field order.** After the fields the contract fixes, the line ends with the work context, `call`, `generation_id`, then `billing`.

What each outcome carries, beyond `provider`, `purpose`, `model` and `outcome`, which every line has:

| Outcome | Requires | Never Carries |
|---|---|---|
| `ok` | — | `reason`, `category`, `attempt` |
| `refused` | `duration` | `reason`, `attempt` |
| `fallback` | `reason` | `category`, `attempt`, `next_in` |
| `retrying` | `attempt`, `reason`, `next_in` | `duration`, `tokens_in`, `tokens_out`, `tokens_total`, `cached_tokens`, `cost`, `cost_basis`, `cost_gap`, `category` |
| `failed` | `reason` | `tokens_in`, `tokens_out`, `tokens_total`, `cached_tokens`, `cost`, `cost_basis`, `cost_gap`, `category`, `next_in` |

The fields it adds:

| Field | Meaning |
|---|---|
| `retry_after` | The wait the vendor asked for on the failed attempt. |
| `provider_code` | The upstream's own status code inside OpenRouter's error body. |
| `routing_attempt` | OpenRouter's own try within this attempt; `0` means it reached no upstream. |
| `routing_attempts` | The companies OpenRouter tried within this attempt, each with what it answered, as OpenRouter names them: `Parasail:429,CoreWeave:429`. |
| `timeout` | The budget the timed-out attempt ran out of, in seconds. Absent when the deadline was the vendor's. |
| `timeout_scale` | How many times the fitted budget the retry of a timeout gets. |
| `next_timeout` | The budget that retry gets, in seconds. |
| `surface` | Where a memory recall ran: `turn0` or `tool`. |
| `pool` | How many candidates the reranker was shown. |
| `picked` | How many of them it chose. |
| `subject` | The file names of the media the describer described. |

### `tool end`

- **The verdict is recorded on the run's meter**: `_observability.tool_failed` for a result that reports a failure, an MCP server's `isError`, `tool_answered` for an answer (`status`; only `web_fetch` records one), `tool_cut` for a result cut at its limit (`cut_at`; only `shell`, and beside `reason=timeout` when a command with a long output ran out its time), and `tool_target` for what a platform tool asked for (`target`, written beside `error` on a failed run). Where a run made more than one platform call, `target` is the last one it named.
- **No path writes `degraded`.** A shortfall nobody should be paged for, such as a cut output, is `ok` with the field that names it.
- **`nxdomain`** is a host DNS says does not exist (`EAI_NONAME`, or glibc's `EAI_NODATA`). A resolver that could not answer is `outcome=error reason=fetch_failed`. macOS reports a host with no network as `EAI_NONAME`; the fleet's Linux reports it as `EAI_AGAIN`.
- **The engine's refusal of a call** is `executor=harness`, with `unknown_tool`, `withheld`, `server_side`, `elision_marker`, `invalid_arguments` or `repeated_refusal` (the same call refused with the same reason and words `_repeats.LIMIT` times in a row in this turn; a transient fault never counts). A tool that raised is `exception`.
- **A server-side tool's line** is written by the adapter, named for the capability (`web_search`, `web_fetch`, `code_execution`), never the vendor's block type.
- **A tool's own fee** rides this line, never the `llm end` line: an image made or edited, a recording transcribed, a grounded search, a server-side web search on a host whose price is not the vendor's own.

### `cost unpriced`

- **A gap is counted per holder**: an adapter or a tool, which lives as long as the wake.
- **`rates_unavailable`** is refuseless's alone: its price is read live from its models list. A failed read is tried again after a wait that starts at 5 seconds and doubles to 5 minutes (never shorter than four times the failed read took). Until a read answers, a call is priced from the list this process last read on the same host with the same key, if that is under an hour old. A gap the list's row decides reads the list again on the same backoff; a gap the call's own usage decides never does.

### `wake end`

- **`deferred`** is written when the router runs the wake again: an outage that exits `75` while `BASECRADLE_WAKE_ATTEMPT` is below `BASECRADLE_WAKE_ATTEMPTS`, or any other fault that exits `1` while `BASECRADLE_WAKE_TRY` is below `BASECRADLE_WAKE_TRIES`. Either on the last attempt or try, or on a wake run without those variables, is `error`.
- **`error`** is the fault's text, or its type when it has none.

### `wake reported_failure`

`kind=outage` is written once per outage per timeline, by the router's last attempt at a delivery, and only when its notice posted. The marker holds the notice's uuid, so a wake on that timeline that finds no peer item no wake has tried does no model work and writes `wake skipped reason=outage_notice`.

| Field | Meaning |
|---|---|
| `agent` | The agent's slug, on a probe line. |

### `wake billing_blocked`

| Field | Meaning |
|---|---|
| `agent` | The agent's slug, on a probe line. |

### `Wake breaker TRIPPED`

A probe line carries only `source` and `agent`.

| Field | Meaning |
|---|---|
| `agent` | The agent's slug, on a probe line. |

### `memory recall`

| Field | Meaning |
|---|---|
| `max_distance` | The distance threshold the search passed. |
| `sentinels` | Sentinel drawers filtered out. |
| `excluded` | Drawers this wake filed from its seeded backlog, kept out of the recall. |

### `key spend`

Read with the brain's `AI_API_KEY` from the two vendors that state a key's spend: refuseless (`GET /credits`) and OpenRouter (`GET /key`). Any other brain writes no line. It is the last line of a wake's work, held to a ten-second deadline on the whole read, and never holds or fails the wake: a figure longer than 32 characters is `invalid_response`, and anything unforeseen is `exception`. The log-grammar probe renders it on every agent, through the same two renderers, at `INFO` with `provider=log_grammar_probe` and no `timeline`.

| Field | Meaning |
|---|---|
| `agent` | The agent's slug, on a probe line. |

### `palace scrub`

Written by `basecradle-harness-scrub-palace`, one line per run.

| Field | Meaning |
|---|---|
| `drawers` | Drawers in the palace. |
| `scrub` | Drawers the report would delete. |
| `held_files` | Source files held back whole, because not every drawer they mined was scaffolding. |
| `review` | Drawers flagged for a person to read. |
| `deleted` | Drawers deleted. Absent on a dry run. |
| `files_removed` | Conversation files removed. Absent on a dry run. |
| `after` | Drawers left. |

### `palace prune`

Written by `basecradle-harness-prune-palace`, one line per run: counts, ids and the plan hash, never a drawer's text. `mode` is `dry-run`, `apply`, `restore` or `discard`.

| Field | Meaning |
|---|---|
| `drawers` | Drawers in the palace, registry rows excluded. On a dry run. |
| `exchanges` | Exchange files with drawers, read. On a dry run. |
| `candidates` | Exchanges that pass the rule's first two clauses. On a dry run. |
| `groups` | Groups offered. On a dry run. |
| `members` | Exchanges in those groups. On a dry run. |
| `copies` | Exchanges a yes to every group would remove. On a dry run. |
| `exceptions` | Members held back as exceptions. On a dry run. |
| `plan` | The plan hash. Absent on a restore and a discard. |
| `backups` | Backups kept from earlier applies. On a dry run. |
| `accepted` | The group ids the agent accepted. On an apply. |
| `files_removed` | Exchange files removed. On an apply. |
| `drawers_deleted` | Drawers deleted with them. On an apply. |
| `skipped` | On an apply, planned files skipped because they no longer match the plan; on a restore, files and drawers already in the store. |
| `files_restored` | Exchange files put back. On a restore. |
| `drawers_restored` | Drawers put back. On a restore. |
| `backup` | The backup's name: the one the apply wrote, or the one restored or discarded. |

## Lines Only It Uses

### Model Calls

#### `provider`

Written once per wake when the brain's vendor runs under the generic OpenAI-compatible profile. A misspelled known vendor is a legal slug and runs generic, and this line is what says so.

| Field | Meaning |
|---|---|
| `profile` | `generic`. |
| `provider` | As in [Fields](../telemetry/contract.md#fields). |
| `sdk_surface` | The surface the adapter speaks: `chat` or `responses`. |
| `host` | The endpoint's host. |

#### `turn truncated`

A brain reply the vendor stopped at the output budget.

| Field | Meaning |
|---|---|
| `provider`, `model`, `step` | As in [Fields](../telemetry/contract.md#fields). |
| `finish_reason` | The vendor's own word for why it stopped: `length`, `max_tokens`, `REASON_MAX_LEN`. |
| `outcome` | `unfinished`: the reply ended the turn, which stays pending. `continued`: the turn went on. |
| `reason` | `output_budget`. |

#### `usage unreported`

Once per wake per model and kind, at `INFO`, when a helper's vendor answered with a usage block of nothing but zeros. A call with no usage block writes no line.

| Field | Meaning |
|---|---|
| `provider`, `model` | As in [Fields](../telemetry/contract.md#fields). |
| `purpose`, `kind`, `endpoint` | As on [`llm end`](../telemetry/contract.md#llm-end). |

#### `describe repeated`

The describer answering again from its once-per-wake memo instead of calling a model. It is not a call.

| Field | Meaning |
|---|---|
| `purpose`, `kind` | As on [`llm end`](../telemetry/contract.md#llm-end). |
| `model` | As in [Fields](../telemetry/contract.md#fields). |
| `subject` | As on [`llm end`](#llm-end). |
| `outcome` | What the first describe's `llm end` said: `ok`, `refused`, `fallback` or `failed`. |

### Tools

#### `direct_message sent`

The push to `@origin`'s phone, delivered.

| Field | Meaning |
|---|---|
| `bytes` | The payload's size in bytes. |
| `title` | The notification's title. |

#### `direct_message failed`

| Field | Meaning |
|---|---|
| `bytes` | The payload's size in bytes. |
| `reason` | `transport` (ntfy never answered), `server_error` (it failed on its own side) or `refused` (a 4xx). |
| `error` | As in [Fields](../telemetry/contract.md#fields). |

#### `tool_call_ids rewritten`

The engine made a response's tool-call ids unique.

| Field | Meaning |
|---|---|
| `renamed` | The ids rewritten, comma-separated. |

#### `re-issued`

An interrupted platform create run again under its deterministic idempotency key.

| Field | Meaning |
|---|---|
| `tool` | The tool whose create was re-issued. |
| `kind` | The create's kind: `message`, `task`, and the rest. |
| `ordinal` | The create's place within its turn. |
| `timeline` | As in [Fields](../telemetry/contract.md#fields). |

#### `publish refused`

One `WARNING` for each publish refused because it carried the exact value of a credential the process holds. Nothing was sent, and the run's `tool end` says `reason=publish_refused`, except for a file saved from code execution, which no tool call made. No line carries the value.

| Field | Meaning |
|---|---|
| `tool` | What refused: `messages`, `tasks`, `send_direct_message_to_origin`, `upload` (every file, whichever tool made it), or an MCP tool's name as the agent knows it. |
| `credential` | The credential's name: the environment variable, or the `env` or `headers` entry of an MCP server file; `an unnamed credential` for one library code handed in without a name. |

### Wakes

#### `wake continuing`

Another pass of the same wake, because work arrived while it ran.

| Field | Meaning |
|---|---|
| `item`, `timeline` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `message` or `task`. |
| `pass` | The pass now starting. |

#### `wake truncated_turn`

| Field | Meaning |
|---|---|
| `item`, `timeline`, `delivery` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `message` or `task`. |
| `reason` | `output_budget`. |

#### `wake stopped`

An item a stopped wake held in flight, settled so no later wake resumes or re-drives it. A `WARNING`: deliberate, and never a page.

| Field | Meaning |
|---|---|
| `item`, `timeline` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `messages`, `assets`, `webhook_events` or `tasks`. |
| `handle` | As in [Fields](../telemetry/contract.md#fields). Absent on `reason=signal`, which reads the claims and not the items. |
| `signal` | As in [Fields](../telemetry/contract.md#fields). Absent on `reason=stop_note`. |
| `reason` | `signal` (the stopping wake settled it) or `stop_note` (a later wake found the turn ending on the stop note). |

#### `wake billing_recovered`

| Field | Meaning |
|---|---|
| `timeline`, `delivery` | As in [Fields](../telemetry/contract.md#fields). |

#### `wake skipped`

| Field | Meaning |
|---|---|
| `timeline`, `delivery` | As in [Fields](../telemetry/contract.md#fields). |
| `reason` | `timeline_deleted` (the delivery's timeline is gone) or `outage_notice` (an outage was announced on the timeline and no peer item there is untried). |

#### `wake failed`

A wake that ended on a fault. It exits `75` when the fault is an outage and `1` otherwise. An ending the router runs again writes no `wake failed`; its `wake end … outcome=deferred` says what happened.

| Field | Meaning |
|---|---|
| `timeline`, `error`, `delivery` | As in [Fields](../telemetry/contract.md#fields). |

#### `degraded`

A turn that ended on the canned stuck note because even its reserve call failed.

| Field | Meaning |
|---|---|
| `timeline`, `detail` | As in [Fields](../telemetry/contract.md#fields). |
| `reason` | `reserve_failed` (the reserve call raised) or `reserve_empty` (it wrote no text). |

#### `claim refused`

| Field | Meaning |
|---|---|
| `item`, `timeline` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `message` or `task`. |
| `reason` | `covered`. |

#### `resuming`

| Field | Meaning |
|---|---|
| `item`, `timeline`, `handle` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `message` or `task`. |
| `resume` | This resume's number, as `n/ceiling`. |
| `reason` | `died_mid_tool_chain`. |

#### `dropped`

An item abandoned at `ERROR`. A drop is never silent.

| Field | Meaning |
|---|---|
| `item`, `timeline`, `handle`, `detail` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `message` or `task`. |
| `reason` | `compacted_away` (its turn was compacted out of the transcript), `context_length` (the resumed turn is over the ceiling and cannot be compacted) or `payload_too_large`. |

#### `re-driving`

| Field | Meaning |
|---|---|
| `item`, `timeline`, `handle` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `message` or `task`. |
| `reason` | `died_before_model` or `died_in_model_call`. |

#### `recovered`

| Field | Meaning |
|---|---|
| `item`, `timeline`, `handle` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `message` or `task`. |
| `action` | What the recovery did: `turn-completed`. |

#### `Wake breaker RESET`

| Field | Meaning |
|---|---|
| `timeline` | As in [Fields](../telemetry/contract.md#fields). |
| `held` | How long the wake was held, in seconds. |

### Speech

#### `posted`

| Field | Meaning |
|---|---|
| `message` | The uuid of the message posted. |
| `timeline`, `chars` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | `tool` (the agent, through the `messages` tool), or one of the BaseCradle Harness's own posts: `failure-report`, `stall-note`. |

#### `post failed`

| Field | Meaning |
|---|---|
| `timeline`, `error` | As in [Fields](../telemetry/contract.md#fields). |
| `kind` | As on [`posted`](#posted). |

### Perception

#### `media described for a model with no vision`

| Field | Meaning |
|---|---|
| `subject` | As on [`llm end`](#llm-end). |
| `describer` | The describer's model id. |
| `model` | The brain's model. |

#### `view image withheld from a model with no vision`

| Field | Meaning |
|---|---|
| `images` | The withheld images' names. |
| `model` | The brain's model. |
| `reason` | `no_image_input`. |

#### `watch video withheld from the model`

| Field | Meaning |
|---|---|
| `video` | The withheld clip's name. |
| `model` | The brain's model. |
| `reason` | `no_image_input` or `undecodable_video`. |
| `detail` | The decoder's account of the failure. Absent on `no_image_input`. |

#### `listen audio withheld from the model`

| Field | Meaning |
|---|---|
| `audio` | The withheld recording's name. |
| `model` | The brain's model. |
| `reason` | `no_audio_input`; `refused` when the vendor would not take the request (every recording new to it has a line, because the vendor does not say which); or `over_request_limit` for one of several played at once, over what the model hears in one request. |
| `detail` | The vendor's own words, on `refused` only. |

#### `image degraded to text`

| Field | Meaning |
|---|---|
| `timeline` | As in [Fields](../telemetry/contract.md#fields). |
| `asset` | The uuid of the posted asset. |
| `filename` | The asset's file name. |
| `model` | The brain's model. |
| `reason` | `no_vision_input`. |

### Context

#### `context attribution`

What the request the model is about to read is made of, in characters, summing exactly to `total`. Measurements only, no verdict.

| Field | Meaning |
|---|---|
| `unit` | `chars`. |
| `session` | The session's channel key. |
| `total` | Every section below, summed. |
| `messages` | Messages in the transcript. |
| `tools` | Characters of the tool schemas. |
| `tools_count` | Tools offered. |
| `brief` | Characters of the operating brief. |
| `brief_*` | Characters of one named part of the brief. |
| `history` | Characters of the transcript. |
| `history_*` | Characters of one transcript section: `charter`, `summary`, `steps`, `user`, `assistant`, `tool`, `server_tools`, `other`. |
| `images` | Characters the images cost. |
| `audio` | Characters the recordings cost. |

#### `context limit`

| Field | Meaning |
|---|---|
| `limit` | The model's context ceiling in tokens. |
| `limit_source` | Where the ceiling came from: `env`, `adapter` or `default`. |
| `compact_at` | The token count compaction starts at. |

#### `context compact`

| Field | Meaning |
|---|---|
| `tokens_in` | The vendor's own count that started compaction. Absent on `emergency=true`. |
| `limit`, `limit_source` | As on [`context limit`](#context-limit). |
| `threshold` | The token count compaction starts at. |
| `messages` | Messages, as `before→after`. |
| `chars` | Characters, as `before→after`. |
| `summarized` | Messages folded into the summary. |
| `emergency` | `true` when compaction ran because the vendor rejected the context. |

### Memory

#### `memory`

One line for each memory operation other than a recall's report. The wake writes `op=recall` and `op=observe` here when the provider's hook fails, and `op=observe result=skipped reason=auto_memory_off` for an exchange, or the part of one, that a message's handling keeps out of memory. The `mempalace` adapter writes one `op=observe` line for each exchange its door decides on, and one `op=refile` line at the start of a wake that found records left unfiled.

```text
INFO memory op=observe provider=mempalace timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2 pieces=1 attempts=1
INFO memory op=observe provider=mempalace result=skipped reason=near_copy timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2
INFO memory op=observe provider=mempalace result=busy timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2 pieces=2 attempts=6
INFO memory op=observe provider=mempalace result=held reason=cut_off timeline=019f6e71-2a12-7b69-a204-0fec1497b9c2
INFO memory op=refile provider=mempalace records=2 filed=2 skipped=0 busy=0 failed=0 unreadable=0 left=0 held=0 near_copy=0
```

| Field | Meaning |
|---|---|
| `op` | `recall`, `observe`, `search`, `palace-binding` or `refile`. |
| `result` | How it ended, where it did not simply succeed: `failed`, `skipped`, `unfile_failed`, `busy` (the palace stayed locked past the retry; the next wake files it) or `held` (a reply cut off at its output budget, kept unfiled while a resume can still finish it). `failed` is a `WARNING`; the rest are `INFO`. |
| `provider` | The memory software. Absent on the wake's own guard line and on `op=palace-binding`. |
| `surface` | As on [`llm end`](#llm-end). |
| `reason` | `auto_memory_off` (the message's handling carries `agent_auto_memory: false`; `chars` is the size of what was left out, which on a turn a later wake finishes includes the notice under each message), `already_filed`, `near_copy` (a recurring task's reply too close to the last one filed for it), `cut_off`, `no_resume` (a held reply filed with its marker line, because nothing can resume its turn any more), or the MemPalace adapters' own slugs. |
| `keys` | The field names of an error envelope MemPalace returned. |
| `type` | The type of an answer that was not a mapping. |
| `palace` | The palace path bound. |
| `config` | The MemPalace config file's path. |
| `timeline`, `chars`, `error` | As in [Fields](../telemetry/contract.md#fields). |
| `pieces` | How many drawers the exchange is filed as. |
| `attempts` | How many times the filing was tried: 1, or up to 6 when the palace's lock refused it. |
| `records` | Records found unfiled at the start of the wake. |
| `filed` | Of those, filed now. |
| `skipped` | Of those, found already filed. |
| `busy` | Of those, refused by the palace's lock past the retry. |
| `failed` | Of those, not filed for any other error. |
| `unreadable` | Of those, whose record could not be read; its marker is kept. |
| `left` | Of those, not tried this wake because the palace was busy. |
| `held` | Of those, cut-off replies whose turn can still be resumed. |
| `near_copy` | Of those, held task replies nothing can resume that the door set aside as near-copies. |

#### `handling unreadable`

A `WARNING` for a message whose handling record the wake found and could not use: not readable, not JSON, not an object, or an `agent_auto_memory` that is neither `true` nor `false`. The message is treated as having none, so its exchange is filed.

| Field | Meaning |
|---|---|
| `item`, `timeline`, `error` | As in [Fields](../telemetry/contract.md#fields). |

#### `memory threshold`

| Field | Meaning |
|---|---|
| `provider` | As in [Fields](../telemetry/contract.md#fields). |
| `max_distance` | `off`, or the threshold in use. |
| `reason` | Why, as a slug. |

### Maintenance

Written by the console scripts, never by a wake.

#### `cleanup blocked`

| Field | Meaning |
|---|---|
| `path` | The path the sweep could not remove. |
| `error` | As in [Fields](../telemetry/contract.md#fields). |

#### `cleanup failed`

| Field | Meaning |
|---|---|
| `error` | As in [Fields](../telemetry/contract.md#fields). |

#### `scrub`

| Field | Meaning |
|---|---|
| `op` | `unlink`. |
| `path` | The path. |
| `error` | As in [Fields](../telemetry/contract.md#fields). |
