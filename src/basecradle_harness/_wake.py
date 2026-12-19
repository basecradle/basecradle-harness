"""One-shot, per-event wake: the entrypoint a router invokes once per platform event.

Poll mode (`TimelineAgent.run`) is a long-lived loop that holds its high-water
mark in memory. Under a router ([basecradle-router](https://github.com/basecradle/basecradle-router))
the model inverts: the router runs a *command* once per platform event, the
process answers the timeline's unseen messages, and exits. Two things the poll
loop never needed become load-bearing:

1. **The high-water mark must persist across processes.** Each wake is a fresh
   process, so the mark cannot live in memory — a router retry or two events
   arriving close together would re-answer the same message. It is stored under
   the agent's `home`, one small file per timeline (`MarkStore`), and advanced
   after every reply so a crash mid-batch resumes without duplicating.
2. **The conversation must persist across processes too** — otherwise the agent
   would re-seed the whole backlog on every wake. That is exactly what a persisted
   `Session` already gives us: with `Harness(home=...)` and a `timeline:<uuid>`
   source, each wake reloads the prior transcript instead of starting blank.

A wake reconciles **every** kind of unseen actionable item on the timeline, not just
messages. Three cases the message scan would otherwise miss:

- A peer's posted **asset**: a file (image, doc, audio) shared on the timeline is an
  item like a message, so it rides the same high-water mark — but the message scan
  reads only messages, so the wake also scans assets and *perceives* a peer's file. An
  image is fetched and shown to the model inline, so a vision-capable agent actually
  sees the picture on wake; media it cannot yet fully perceive (a doc, audio, video)
  degrades to a description naming the file and its type, with the `view`/`read`/`listen`
  tools available to engage further on demand.
- An inbound **webhook delivery**: a received `webhook_event` lands on the timeline as an
  item, but the message scan reads only messages, so the wake fetches unseen ones through
  the SDK's webhook-events read surface, under their own high-water mark, and acts on them.
- A newly-**activated task**: a `task.activated` wake fires when a scheduled task comes
  due, but the activation is not a fresh timeline item the scan surfaces — so the wake
  lists the timeline's *activated* tasks and carries out the instructions of any it has
  not handled yet. Activated tasks are tracked by a persisted seen-set rather than a
  high-water mark, because activation order does not track creation order (a task
  scheduled earlier can come due later) and a task has no terminal status to mark done.

So a peer woken by `webhook_event.received`, `task.activated`, or an asset post
perceives and acts on the trigger, with the same idempotency across processes the
message path has. **The actor self-filter is the safety property running through all of
it:** messages and assets are skipped when the agent authored them, so it never reacts
to — or wake-loops on — its own posts, most importantly an image it just generated.

**A wake posts nothing of its own** (the Unspoken Channel, issue #293). It engages the
model on what it found; whether anything reaches the timeline is the model's decision,
taken by calling the `messages` tool. The turn's final text is *unspoken* — written to
the agent's log (`log_unspoken`), handed to its memory, shown to its own next turn, and
never posted.
The only messages this file still creates are the harness's own notices for when the model
cannot be reached (the provider-failure report, its outage notice, the stall note), never the
agent talking. So a wake in which the agent chose silence posts nothing and says `posted=0` —
and that is a *decision on the record*, not a failure: the reasoning behind it is in the
journal.

Everything else — identity, Dashboard onboarding, turning messages into turns,
the newest-first scan up to the mark — is shared with `TimelineAgent`.

The command is `basecradle-harness-wake --timeline <uuid>` (also runnable as
`python -m basecradle_harness`); see `main`. **In production it works from the timeline
uuid alone** — the router wakes a harness agent with `--timeline <uuid>` and nothing
else (see basecradle-router `wake_command`), never naming the item that fired the wake.
So the reconcile cannot lean on a trigger: each kind surfaces its own newest unseen item
on a first wake and everything past its mark thereafter, with no router help. The optional
`--message`, `--event`, and `--asset` uuids still name a triggering item when a manual or
future-router invocation passes one — each sharpens its own first-wake bootstrap (see
`_bootstrap_split` and `_bootstrap_stream`) — but they are not required for a delivery,
asset, or task to be acted on.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from urllib.parse import quote, unquote
from uuid import UUID, uuid4

import httpx

try:  # advisory locks: POSIX only, and only the claim store uses them (see `_locked`)
    import fcntl
except ImportError:  # pragma: no cover - Windows; the package must still import there
    fcntl = None  # type: ignore[assignment]
from basecradle import BaseCradle, BaseCradleError, NotFoundError

from basecradle_harness import (
    _anthropic_rates,
    _google_rates,
    _openai_rates,
    _refuseless_pricing,
)
from basecradle_harness._assets import _describe, _is_image, image_input, model_sees_images
from basecradle_harness._attempts import (
    another_attempt_follows,
    another_try_follows,
    last_attempt,
    retried,
)
from basecradle_harness._basecradle import (
    _PROVIDER_BASE_URLS,
    DEFAULT_CONTEXT_MESSAGES,
    _as_turn,
    _as_uuid,
    _client_from_env,
    _compactor_from_env,
    _config_from_env,
    _configure_logging,
    _context_messages_from_env,
    _incoming_text,
    _max_context_tokens_from_env,
    _max_output_tokens_from_env,
    _max_steps_from_env,
    _max_steps_override_from_env,
    _messages_since,
    _onboard_from_env,
    _parse_created_at,
    _profile_from_env,
    _recent,
    _require_no_server_builtins,
    _resolve_tools,
    _resolve_tools_and_provider,
    _response_retries_from_env,
    base_url_override,
    operator_output_cap,
    resolved_model_params,
    system_turns_from_env,
)
from basecradle_harness._breaker import (
    WakeBreaker,
    breaker_reset_line,
    breaker_settings_from_env,
    breaker_tripped_line,
)
from basecradle_harness._brief import (
    brief_parts,
    brief_section_sizes,
    fetch_dashboard_md,
    join_brief,
    render_brain,
    render_budget,
    render_defects,
    render_harness,
    render_manifest,
    render_mcp,
    render_safety,
    render_your_home,
)
from basecradle_harness._code import CodeExecutionBridge
from basecradle_harness._context import Compactor
from basecradle_harness._describer import (
    DESCRIBER_API_KEY_VAR,
    DESCRIBER_CREDENTIALS_FILE_VAR,
    DESCRIBER_LOCATION_VAR,
    DESCRIBER_PROJECT_VAR,
    described_caption,
    describer_model_from_env,
    describer_providers_from_env,
    describer_required_env,
    describer_stack_from_env,
    describer_surface_from_env,
)
from basecradle_harness._engine import OUTPUT_BUDGET, TurnHook, compose_hooks, is_truncation_note
from basecradle_harness._exceptions import (
    TRANSIENT_FAILURES,
    EngineError,
    HarnessError,
    ProviderBillingError,
    ProviderContextLengthError,
    ProviderError,
    ProviderPayloadTooLargeError,
    ProviderTimeoutError,
)
from basecradle_harness._google import (
    CREDENTIALS_FILE_VAR,
    LOCATION_VAR,
    PROJECT_VAR,
    credentials_file_state,
    reported_credentials_file,
)
from basecradle_harness._handling import (
    HANDLING_DIR_ENV,
    TEST_NOTICE,
    auto_memory_off,
    without_notice,
)
from basecradle_harness._harness import Harness
from basecradle_harness._idempotency import (
    ASSET,
    MESSAGE,
    STALL_NOTE,
    TASK,
    IdempotencyKeys,
    creates,
    interrupted,
)
from basecradle_harness._idempotency import key as mint_key
from basecradle_harness._install import (
    charter_from_env,
    overlay_provider,
    prompt_text,
    system_prompt_text,
)
from basecradle_harness._journal import owned_streams, route_crashes
from basecradle_harness._key_spend import log_key_spend
from basecradle_harness._mcp import (
    McpImageStore,
    McpServerConfig,
    _timeout_from_env,
    load_mcp_configs_report,
)
from basecradle_harness._mcp_oauth import status as sign_in_status
from basecradle_harness._memory_provider import (
    MemoryExchange,
    MemoryProvider,
    MemoryScope,
    describe_memory_provider,
)
from basecradle_harness._messages import ImageContent, Message
from basecradle_harness._mining import strip_injected
from basecradle_harness._observability import (
    BLUE,
    COST_BASIS_COMPUTED,
    GREEN,
    RED,
    TIMELINE_ENV,
    YELLOW,
    bounded,
    delivery_id,
    describe_provider,
    head,
    in_wake,
    kv,
    last_word,
    log_unspoken,
)
from basecradle_harness._platform import PlatformContext, bind_platform_tools, explain
from basecradle_harness._plugins import ResolvedTools
from basecradle_harness._provider import Provider
from basecradle_harness._report import (
    BILLING,
    OUTAGE,
    PERMANENT,
    STALL_NOTHING_WRITTEN,
    STALL_PAST_BUDGET,
    STALL_UNREPORTED,
    BillingState,
    OutageState,
    billing_onset_line,
    billing_repeat_line,
    classify,
    is_outage,
    outage_body,
    report_body,
    stall_body,
    stall_detail,
    verbatim,
)
from basecradle_harness._rerank import (
    RERANK_MODEL_VAR,
    RERANK_PROVIDERS_VAR,
    providers_from_env,
)
from basecradle_harness._rerank import (
    base_url_from_env as rerank_base_url_from_env,
)
from basecradle_harness._rerank import (
    ignore_from_env as rerank_ignore_from_env,
)
from basecradle_harness._rerank import (
    order_from_env as rerank_order_from_env,
)
from basecradle_harness._retry import fault_slug
from basecradle_harness._session import INTERRUPTED, STOPPED_NOTE, Session, turn_work
from basecradle_harness._stop import WakeStopped
from basecradle_harness._stop import die as die_by_signal
from basecradle_harness._stop import install as install_stop_handler
from basecradle_harness._timeouts import output_cap
from basecradle_harness._tools import Tool
from basecradle_harness._unspoken import NoReplyInformer, SpeechLedger, is_one_on_one
from basecradle_harness._version import __version__

_log = logging.getLogger("basecradle_harness")

# The kinds of timeline item the wake reconciles. Messages and webhook events are
# creation-ordered streams tracked by a high-water mark (below); activated tasks are
# not (a task scheduled earlier can activate later, and a task has no "done" status),
# so they are tracked by a persisted seen-set instead. `messages` keeps the original
# on-disk mark location so a deployed agent's existing marks still resolve.
_MESSAGES = "messages"
_EVENTS = "webhook_events"
_TASKS = "tasks"
_ASSETS = "assets"

#: The kinds whose idempotency record is a `SeenStore` **set** rather than a `MarkStore` cursor.
#: The distinction is the one thing `_settle` branches on, and it is *only* about how the record
#: refuses to pass an unsettled item — a cursor must stop dead at it, a set need only omit it.
_SEEN_KINDS = frozenset({_TASKS})


class MarkStore:
    """Per-timeline, per-kind high-water marks, persisted under the agent's home.

    One file per (kind, timeline) — `<root>/marks/<timeline>.txt` for messages (the
    original location, kept for backward compatibility) and
    `<root>/marks/<kind>/<timeline>.txt` for any other kind, the uuid percent-encoded
    into a safe filename — holding the uuid of the newest item of that kind the agent
    has handled. This is what makes wake mode idempotent across separate processes:
    the next wake reads the mark and skips everything at or before it. Messages and
    webhook events advance their marks independently, so reconciling one never
    re-surfaces the other.

    **A mark is written atomically** (issue #526). It used to be a plain `write_text`: truncate,
    then write. A reader landing between the two — a concurrent wake, or the cleanup sweep — read
    an empty file, and `get` reads empty as **no mark**, which sends the message path into its
    first-wake bootstrap and a reply reaching back to the agent's last post. A kill between them
    (or `ENOSPC` after the truncate) left it that way for every later wake. Temp, `fsync`,
    `os.replace` — the discipline `Session._save` already keeps — means a reader sees the old mark
    or the new one, and nothing else.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def get(self, timeline: str, *, kind: str = _MESSAGES) -> str | None:
        path = self._path(timeline, kind)
        if not path.exists():
            return None
        return path.read_text().strip() or None

    def set(self, timeline: str, uuid: str, *, kind: str = _MESSAGES) -> None:
        path = self._path(timeline, kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            with open(temp, "w") as handle:
                handle.write(uuid)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            # Success renamed it away; a failure must not leave a stray copy. A *kill* inside the
            # window still can, and the cleanup sweep removes those (`_cleanup._MARK_TEMP`).
            temp.unlink(missing_ok=True)

    def _path(self, timeline: str, kind: str = _MESSAGES) -> Path:
        # Messages live directly under `marks/` (the original layout); every other
        # kind gets its own subdirectory, so the namespaces never collide.
        base = self.root / "marks"
        folder = base if kind == _MESSAGES else base / kind
        return folder / f"{quote(timeline, safe='')}.txt"


class SeenStore:
    """Per-timeline sets of handled item uuids, persisted under the agent's home.

    A high-water mark works for a creation-ordered stream (messages, webhook events):
    everything at or before the mark is seen. Activated **tasks** are not such a
    stream — a task scheduled earlier can activate later, so activation order does not
    track creation order, and a task carries no terminal "done" status the agent could
    set. So idempotency here is a *set*: the uuids already acted on, persisted one per
    line under `<root>/seen/<kind>/<timeline>.txt`. Appended to (not rewritten) after
    each item is handled, so a crash mid-batch resumes without re-acting on the rest.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def all(self, timeline: str, *, kind: str) -> set[str]:
        path = self._path(timeline, kind)
        if not path.exists():
            return set()
        return {line.strip() for line in path.read_text().splitlines() if line.strip()}

    def add(self, timeline: str, uuid: str, *, kind: str) -> None:
        path = self._path(timeline, kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(uuid + "\n")

    def _path(self, timeline: str, kind: str) -> Path:
        return self.root / "seen" / kind / f"{quote(timeline, safe='')}.txt"


#: What this wake decided about one item it read — the input to the two things `_settle` does.
#:
#: - `_FINAL`  — its fate is already decided (settled claim, own post). Mark may pass.
#: - `_OURS`   — this wake is answering it; `_settle` commits it, and *then* the mark may pass.
#: - `_PENDING`— **not** settled and **not** ours, so the mark may **never** pass it: an item a *live*
#:   concurrent wake is holding (it could still die holding it, and a mark past it would hide it
#:   forever), or one this wake declined to start (out of funds, a turn left cut off). Each means
#:   the same thing to the mark — *undecided* — which is the only thing the mark cares about.
_FINAL = "final"
_OURS = "ours"
_PENDING = "pending"

#: The provider failures a wake **reports to the timeline** rather than letting propagate to a
#: router-retry loop (issue #336). The adapters classify a fault into these typed classes; the wake
#: catches this tuple around every model call and hands it to `_report_provider_failure`, which posts
#: the verbatim vendor error mechanically. Exactly the three the adapters actually *produce* as
#: reportable — a payload too large (the @briggs case), an out-of-funds account, and a context
#: overflow that could not self-heal. A **generic** malformed-request 4xx is deliberately absent: it
#: stays a plain `ProviderAPIError` and propagates (a fixable config defect, not a permanent property
#: of the peer's content — see `_exceptions.ProviderRequestError`). `ProviderContextLengthError` is
#: here only for the residual uncompactable case; the common case self-heals before this catch.
_REPORTED_FAILURES = (
    ProviderPayloadTooLargeError,
    ProviderContextLengthError,
    ProviderBillingError,
)

#: The three phases of a claim. `in-flight` is the *only* one that is not a final disposition:
#: it says a wake took the item and has not yet finished with it. The other two are terminal —
#: the item will never be acted on again, and the high-water mark may safely pass it.
_IN_FLIGHT = "in-flight"
_DONE = "done"
_ABANDONED = "abandoned"

#: How long an `in-flight` claim whose recorded pid *still resolves to a live process* may go
#: **without its owner making progress** before it is treated as orphaned anyway. It exists for
#: exactly one case: the box rebooted (or the process died long ago) and the kernel handed that
#: pid to an unrelated process, so the liveness check answers "alive" about a wake that is long
#: gone. It must never fire on a wake that is genuinely still working — that would re-drive an
#: item a live wake is mid-way through answering, and post twice.
#:
#: **What keeps that true is the heartbeat, not the number** (issue #532). This used to argue that
#: a wake is bounded by `max_steps` model calls, so six hours could never pass inside one. It is
#: not: a step dispatches any number of tool calls, a `shell` call runs up to ten minutes, the step
#: budget is raisable, and the router sets no timeout on a wake — one turn can outlast six hours.
#: So a wake refreshes the `at` of every claim it holds as it makes progress (`ClaimStore.beat`,
#: driven by the engine on every step and every tool completion, and after each read-pace), and
#: "older than six hours" now means "no progress for six hours". At the shipped settings no single
#: uninterrupted phase comes near that — one model call with its retries, one tool call (a `shell`
#: call is capped at ten minutes), one pacing read (capped at `HARNESS_PACE_CEILING_SECONDS`,
#: issue #1061). An operator who raises the knobs (`HARNESS_MCP_TIMEOUT`,
#: `HARNESS_RESPONSE_RETRIES`, a very high `HARNESS_PACE_CEILING_SECONDS`) far enough can still
#: stretch one phase past it; the bound is theirs to keep.
_CLAIM_STALE_AFTER = 6 * 60 * 60

#: How many times the recovery will **resume** one item before it stops and says so (issue #589).
#:
#: A resume replays the dead turn's whole accumulated context into the model, and a turn that died
#: because it was too heavy — or too slow, or on a provider that was failing — dies the same way,
#: only heavier, since each failed attempt leaves its partial work in the transcript. Nothing used
#: to count that: on 2026-09-29 @glm-5.2 resumed one item four times in a row, and the loop broke
#: only because the peer changed the ask. The founder's ruling: *a bad ask should cost one wasted
#: wake and a visible stall, never a crash loop.*
#:
#: **What counts is a failure of the turn, never of the environment.** Three things say this turn
#: cannot be finished: a resume that **timed out** (the in-wake retry already doubled its budget),
#: a resume the box **killed** (the crash loop itself — `Claim.resumes` is written when a resume
#: starts, so a kill needs no one to report it), and a continuation cut off at the output budget
#: **having written nothing** (a reasoning model spending its whole cap on thinking — "progress"
#: that grows nothing but the truncation notes). Everything else is put back (`ClaimStore.recount`):
#: an out-of-funds refusal, an exhausted 5xx or 429, a dropped connection, a platform error, a
#: harness fault. Those say nothing about this turn, they are the path an outage takes, and issue
#: #336 decided an outage must leave the peer's message answerable once it clears — the reason a
#: **re-drive** is not counted either. A continuation that *did* write clears the count: a long
#: answer continued again and again is converging (issue #490).
#:
#: Two, not one: a single resume can be spent on bad luck that outlasted the in-wake retries — a
#: provider slow at the wrong moment, a box restarted mid-resume — and the second is what tells a
#: pattern from luck. After the second, the harness posts a stall note and abandons the item
#: (`WakeAgent._stall`); when the second was a kill, the next wake stalls it before calling the
#: model at all.
RESUME_CEILING = 2

#: The exit code of a wake that **gave up on an outage** (issue #951): sysexits' ``EX_TEMPFAIL``,
#: the contract with the router (basecradle-router#527) that this wake may succeed if it is simply
#: run again later. The router answers it alone with its patient schedule — about 1, 5 and 30
#: minutes, four attempts in all — where every other non-zero exit keeps its three quick tries. So
#: it is returned for exactly one ending: a temporary provider fault (`_report.is_outage`) that
#: outlasted every in-call retry and left work pending. Everything else keeps the code it had.
EX_TEMPFAIL = 75

#: The verdict on a wake that gave up on an outage **while another attempt follows** (issue #957):
#: the router's own word for the same ending (basecradle-router#527), so the two halves say one
#: thing. Not a failure, so the fleet's *Wake Failed* count, which reads ``outcome=error``, does not
#: take it; the last attempt, and a wake no attempt follows, still end ``outcome=error``.
DEFERRED = "deferred"

#: The most passes one wake runs (issue #596). A turn cut off at the output budget costs at most
#: `RESUME_CEILING` passes beyond the one that cut it off before it is finished or stalls — a stall
#: settles it and clears the latch within its own pass — so this allows four such turns in one wake.
#: It is a backstop against a defect, never the thing that ends an ordinary loop; reaching it logs
#: `wake deferred` for whatever is still waiting.
_MAX_WAKE_PASSES = 1 + 4 * RESUME_CEILING

#: The two stall details that say a turn kept running out of its output budget (issue #596).
_BUDGET_DETAILS = frozenset({STALL_PAST_BUDGET, STALL_NOTHING_WRITTEN})

#: The internal outcome a stalled resume records in `WakeAgent._resumed`, so the other messages of
#: the batch that turn carried are abandoned with it — never committed as if it had finished, and
#: never resumed again. Not a disposition: `_recover_orphan` turns it into `_FINAL`.
_STALLED = "stalled"

#: The least time between two refreshes of one held claim (issue #532). The heartbeat fires on every
#: step and every tool completion, and a message batch is claimed up front, so without a gate its
#: write cost would scale with the step count times the batch. Gated, it is bounded by wall clock:
#: at most one small atomic write per held claim per interval — and an interval this far below
#: `_CLAIM_STALE_AFTER` leaves a live wake hours of margin even across the longest single call.
_CLAIM_BEAT_EVERY = 5 * 60


@dataclass(frozen=True)
class Claim:
    """What a wake wrote down about an item it took: which phase it reached, and who took it.

    The owner is identified by **both** the process (`pid`) and the *wake* (`wake`, unique per
    pass of a `WakeAgent.wake()` call — `_reconcile`; a wake that finishes its own cut-off turn runs
    more than one, issue #596). The pid alone is not enough: a process can run several wakes in
    sequence (the poll loop does), and a claim left `in-flight` by an *earlier* wake of the
    **same** process is unambiguously orphaned — that wake is over, whatever happened to it —
    even though its pid is very much alive. Keying liveness on the pid alone would read that as
    "the owner is still running" and never recover it.
    """

    phase: str
    pid: int | None = None
    wake: str | None = None
    at: float | None = None
    reason: str | None = None
    #: How many resumes of this item have failed **on the turn itself** since it last made progress
    #: (issue #589). Counted when a resume *starts* — written into the take-over record before the
    #: model is called — so a resume the box killed counts, and then settled by how it reported back
    #: (`ClaimStore.recount`): a timeout keeps it, progress clears it, and a fault of the provider,
    #: the platform or the harness puts it back. `RESUME_CEILING` reads it; a record written before
    #: it existed reads ``0``, which is where it stood. On an in-flight claim, `reason` is the last
    #: counted failure, the vendor's text whole and as written; a stall note judges and cuts it.
    resumes: int = 0

    @property
    def settled(self) -> bool:
        """Is this item's disposition **final** — never to be acted on again?

        The load-bearing question for the high-water mark: the mark is a *cursor*, so it may only
        pass an item whose fate is decided. Passing an `in-flight` item would hide it forever if
        the wake holding it then died — which is the exact bug this whole mechanism exists to fix.
        """
        return self.phase in (_DONE, _ABANDONED)


def _process_alive(pid: int | None) -> bool:
    """Is `pid` a live process on this box? Signal 0 tests existence without delivering anything.

    A `PermissionError` means the process exists but belongs to another user — **alive**. Reading
    it as dead would orphan a claim a live wake still owns. Claims are box-local, so the pid
    namespace is local too (if agents ever shared a claim dir across boxes, this assumption breaks
    — nothing does today).
    """
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _orphaned(claim: Claim, *, pid: int, wake: str, now: float | None = None) -> bool:
    """Did the wake holding this `in-flight` claim die without finishing?

    **The safe direction is "no".** A false *no* costs a delay — the item is re-driven on some
    later wake. A false *yes* re-drives an item a live wake is still answering, and posts it twice.
    So the tests run from most certain to least:

    1. **This very wake owns it** → obviously not orphaned.
    2. **An earlier wake of *this* process owns it** → orphaned, certainly. A process runs its
       wakes one at a time (`wake()` is synchronous), so a claim from a different wake of the same
       pid belongs to one that is already over. Judging this by pid alone would call it "alive"
       and never recover it — which is exactly what a single-process poll loop would hit.
    3. **Another process owns it** → ask the OS whether that process still exists.
    4. **It says alive, but the claim is ancient** → the pid was reused (the box rebooted and the
       kernel handed the number to something unrelated). `_CLAIM_STALE_AFTER` catches it — and the
       owner's heartbeat keeps a *working* wake's claim younger than that (issue #532).

    Note pid reuse can only ever make step 3 answer "alive" about a *dead* wake, so it delays a
    recovery rather than causing a duplicate — the safe direction, with step 4 as the backstop.
    """
    if claim.phase != _IN_FLIGHT:
        return False
    if claim.wake == wake:
        return False
    if claim.pid == pid:
        return True  # an earlier wake of this same process: it is over, whatever became of it
    if not _process_alive(claim.pid):
        return True
    age = (now if now is not None else time.time()) - (claim.at or 0.0)
    return age > _CLAIM_STALE_AFTER


#: How far `ClaimStore.effective_owner` will follow a chain of take-overs before giving up. A
#: recovery that dies can itself be recovered, so the chain is real — but it is one hop per crashed
#: wake, so any depth beyond a handful means the records are corrupt, and spinning on them is worse
#: than the stalled item they describe.
_TAKEOVER_HOPS = 16

#: The file in a mark-backed kind's claims directory that records how far the cleanup sweep has
#: pruned it (issue #526): every item at or below this uuid has had a *final* claim, and its claim
#: file may be gone. `ClaimStore.claim` reads it, so a pruned claim can never be won again.
_PRUNED_THROUGH = ".pruned-through"

#: The claim phases the sweep may prune: an item in one of them will never be acted on again.
_PRUNABLE = frozenset({_DONE, _ABANDONED})


def _read_claim(path: Path) -> Claim | None:
    """Read a claim record from `path` — the one parser, shared by the claim and its take-over token.

    Two shapes are tolerated rather than trusted, and **both degrade to `done`** — the conservative
    reading, because `done` only ever costs a *skip*, while a wrong `in-flight` could re-drive an
    item that was already answered.
    """
    try:
        stored = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        # Decoded inside the guard, never by `read_text`: bytes that are not UTF-8 are unparseable
        # contents like any other, and a `UnicodeDecodeError` escaping here failed every wake that
        # read the claims directory — the bootstrap's orphan scan included — rather than one item.
        raw = stored.decode("utf-8").strip()
        if not raw:
            return Claim(phase=_DONE)  # legacy: the pre-#285 code wrote an empty claim
        data = json.loads(raw)
        return Claim(
            phase=str(data["phase"]),
            pid=data.get("pid"),
            wake=data.get("wake"),
            at=data.get("at"),
            reason=data.get("reason"),
            resumes=_resumes_of(data.get("resumes")),
        )
    except (ValueError, KeyError, TypeError):
        _log.warning(
            "Unreadable claim record at %s; treating it as done rather than re-driving an item "
            "we cannot reason about.",
            path,
        )
        return Claim(phase=_DONE)


def _resumes_of(raw: object) -> int:
    """A claim's resume count from its record — ``0`` for anything that is not a count.

    ``0`` is the conservative reading in the one direction that matters: it is exactly what every
    record said before the count existed, so an unreadable value costs at most the resumes the
    ceiling would have spared, never a stall note posted over a turn that had one resume in it.
    """
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _payload(claim: Claim) -> dict[str, object]:
    """A claim as the JSON it persists as. One shape, so a `claim()` and a `commit()` cannot drift."""
    payload: dict[str, object] = {
        "phase": claim.phase,
        "pid": claim.pid,
        "wake": claim.wake,
        "at": claim.at,
    }
    if claim.reason is not None:
        payload["reason"] = claim.reason
    if claim.resumes:
        # Written only when there is one, so every record that never needed it is byte-identical
        # to what it was before issue #589.
        payload["resumes"] = claim.resumes
    return payload


#: Set once a directory lock has failed and the store fell back to working without one, so the
#: WARNING is said once per process rather than on every claim.
_LOCK_FALLBACK_SAID = False


class LockUnavailable(OSError):
    """A claims directory's advisory lock could not be had, so a caller that *required* one
    declined to run (issue #536).

    Its own class rather than the bare `OSError` `_locked` used to raise, because the cleanup
    sweep grades the two differently and cannot tell them apart by errno. A refused **write** is a
    sandbox narrower than the sweep, and it fails the run. A refused **lock** is the designed skip
    this contract has always specified — a filesystem that does not do `flock` (some NFS mounts),
    or a platform with no `fcntl` at all — and nothing is wrong with the box. Left
    indistinguishable, every claims directory on such a host would be reported un-cleanable on
    every run, forever, under a diagnosis naming a sandbox that is perfectly correct.

    It subclasses `OSError` so every existing handler still catches it.
    """


@contextmanager
def _locked(folder: Path, *, shared: bool, required: bool) -> Iterator[int]:
    """Hold an advisory `flock` on a claims directory; yield its descriptor (issue #526).

    **What it serializes.** `claim` holds it *shared* across its coverage check and its link;
    the cleanup sweep holds it *exclusive* while it raises the watermark and while it unlinks
    settled claims; `reclaim` holds it *exclusive* while it re-reads a claim and writes over it.
    So a sweep can never remove a claim between a wake's "is this covered?" and its link, and two
    sweeps can never interleave a watermark read with a write. Wakes do not exclude each other:
    the exclusive link still decides every race between them, exactly as before.

    **When it cannot be had.** Without `fcntl` (Windows) there is no lock, and a directory whose
    filesystem refuses one (some NFS mounts) raises. `required` decides what that means: the
    sweep passes True and skips the directory, because pruning unlocked is the thing the lock
    exists to prevent; a wake passes False and carries on unlocked, logging it once, because
    refusing to claim would stall every item on the timeline — and `claim`'s post-link check
    still stands behind it.

    A required lock that cannot be had raises `LockUnavailable`, not a bare `OSError`, so that the
    skip this docstring promises is distinguishable from a write the box refused (issue #536).
    """
    global _LOCK_FALLBACK_SAID
    fd = os.open(folder, os.O_RDONLY)
    try:
        if fcntl is None:
            if required:
                raise LockUnavailable("advisory file locks are unavailable on this platform")
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            except OSError as error:
                if required:
                    # `*error.args` keeps the errno and strerror; only the class changes.
                    raise LockUnavailable(*error.args) from error
                if not _LOCK_FALLBACK_SAID:
                    _LOCK_FALLBACK_SAID = True
                    _log.warning("Claims run without a directory lock on %s: %s", folder, error)
        yield fd
    finally:
        os.close(fd)  # releases the lock


def _prunable(path: Path) -> bool:
    """Is the claim at `path` final by its own record — empty (legacy), `done`, or `abandoned`?"""
    try:
        raw = path.read_text().strip()
    except OSError:
        return False
    if not raw:
        return True
    try:
        return json.loads(raw).get("phase") in _PRUNABLE
    except (ValueError, AttributeError):
        return False


class ClaimStore:
    """Per-item atomic claims, so concurrent wakes handle each item exactly once — and so a
    **crashed** wake's item can be re-driven instead of silently dropped (issue #285).

    A high-water mark (`MarkStore`) and a seen-set (`SeenStore`) make a wake idempotent
    across *sequential* processes — a later wake reads the record and skips. Neither is
    safe across *concurrent* ones: two wakes firing at once (an upload posts
    `asset.created` and `message.created` together, so the router spawns two) both read the
    same record, both find the same message unseen, and both reply — the live duplicate, or
    worse a duplicated tool action. A claim closes that race with the one operation a POSIX
    filesystem makes atomic: an exclusive create. The first wake to create
    `<root>/claims/<kind>/<timeline>/<uuid>` wins and acts; a concurrent create raises
    `FileExistsError`, so the loser knows the item is already owned and skips it.

    **The claim is two-phase, and that is what makes a dead wake recoverable.** The exclusive
    create still decides the *race* — unchanged, and it is still the whole synchronization. What
    is new is that the file has *contents*: the phase the owning wake reached (`in-flight` →
    `done` / `abandoned`), and the pid that took it. A wake that dies mid-turn leaves an
    `in-flight` claim whose owner is gone, and a later wake can *see* that and decide, from
    evidence, whether re-driving the item is safe (`WakeAgent._recover_orphans`).

    Before this, claiming happened *before* acting and the item was marked seen at the same
    instant — so any hard failure between the claim and the reply (the provider is down, the
    process is killed) meant the peer's message was marked seen, never answered, and **never
    looked at again by any future wake**. It was gone, silently. That was a deliberate
    at-most-once trade (a dropped reply beats a backlog re-answered with side effects on every
    later wake), and the trade is now unnecessary: the phase says which of the two happened.

    **Legacy claims read as `done`.** A claim file written by the pre-#285 code is *empty*. The
    old code only ever created a claim for an item it was about to mark seen, so an empty claim
    means "the old code took this item" — final, by construction. Reading it as `done` reproduces
    the old behavior exactly and can never re-drive history on the upgrade wake. This is
    load-bearing for the fleet rollout: @jt and @glm-5.2 have live claim dirs.

    **Settled claims are pruned, and a pruned claim can never be won again** (issue #526). One file
    per handled item used to accrue for the life of the timeline. The cleanup sweep now removes a
    claim once it is final **and** its item is covered by the kind's record: at or below the
    high-water mark in uuid order, or in the task seen-set (`prune_settled`). Being covered is
    not, by itself, a proof that nothing will read the claim again — a wake that listed the item
    before the record moved can still reach `claim` for it hours later, and a mark can read as
    missing or move backward under a concurrent wake. So the proof is not left to timing: `claim`
    itself refuses a covered item (`_covered`). For a mark-backed kind that reads the
    **pruned-through watermark**, which the sweep writes durably *before* it unlinks anything and
    never lowers; for tasks it reads the seen-set, which is append-only. `claim` holds the claims
    directory's lock *shared* across that check and its link, and the sweep holds it *exclusive*
    while it prunes (`_locked`), so nothing is removed in between and a covered item is never in
    flight; a second check after the link stands behind a wake that must run unlocked. `reclaim`,
    the only other way to act on an item, backs off a claim that is final, gone, or no longer an
    orphan.
    """

    def __init__(self, root: str | Path, *, wake: str | None = None) -> None:
        self.root = Path(root)
        #: This wake's identity, stamped into every claim it takes (see `Claim`). Defaults to a
        #: fresh one so a store built ad hoc (a test, a script) still writes a well-formed record.
        self.wake = wake or uuid4().hex

    @property
    def wake(self) -> str:
        return self._wake

    @wake.setter
    def wake(self, value: str) -> None:
        """A new wake holds nothing yet (issue #532).

        What the last wake of this process still held is *its* business: an orphan for this wake
        to recover (`_orphaned` rule 2), never a claim to keep alive. Refreshing it under the new
        identity would make it read as this wake's own, and it would never be recovered at all.
        """
        self._wake = value
        #: Every in-flight claim this wake holds, keyed ``(timeline, kind, uuid)``, with when it was
        #: last refreshed on both clocks (monotonic, wall) — what `beat` keeps young.
        self._held: dict[tuple[str, str, str], tuple[float, float]] = {}

    def _hold(self, timeline: str, kind: str, uuid: str) -> None:
        """Start keeping a claim this wake just took alive — `claim` and `reclaim` both call it."""
        self._held[(timeline, kind, uuid)] = (time.monotonic(), time.time())

    def beat(self) -> None:
        """Refresh every in-flight claim this wake holds, at most once per `_CLAIM_BEAT_EVERY`.

        The heartbeat (issue #532). The engine calls it through the session's progress hook on
        every step and every tool completion, so a claim's age means *time since its owner last
        made progress* — which is what `_orphaned`'s age rule has always claimed to measure. It
        **never raises**: a refresh that fails is logged and retried after the next interval, and
        the turn carries on, because the worst a missed refresh can do is let a claim age, which
        is where it stood before the heartbeat existed.
        """
        mono, wall = time.monotonic(), time.time()
        for key, (last_mono, last_wall) in list(self._held.items()):
            # Due by **either** clock. The gate wants a monotonic clock (a wall clock can jump), but
            # `_orphaned` measures age on the wall clock, and a monotonic one stops across a host
            # suspend or a VM pause — after six hours paused, a claim is already stale by the wall
            # clock while the monotonic gate still says the last beat was a moment ago.
            if mono - last_mono < _CLAIM_BEAT_EVERY and wall - last_wall < _CLAIM_BEAT_EVERY:
                continue
            self._held[key] = (mono, wall)  # attempted: a failure retries after the interval
            timeline, kind, uuid = key
            try:
                if not self._refresh(timeline, kind, uuid):
                    del self._held[key]
            except OSError as error:
                _log.warning(
                    "Could not refresh the claim on %s %s; it keeps aging until the next beat: %s",
                    kind,
                    uuid,
                    error,
                )

    def _refresh(self, timeline: str, kind: str, uuid: str) -> bool:
        """Rewrite one held claim with a fresh `at`. False if it is no longer this wake's to keep.

        Compare, then write, under the directory's exclusive lock — the same one `reclaim` holds to
        re-read and write — so a take-over and a refresh can never interleave. It refreshes only a
        claim that is still `in-flight` **and** still names this wake; once a take-over has written
        its own record the claim names someone else, and this leaves it alone. Only `at` changes.

        **A take-over *token* is not a reason to stop, and stopping there would be the bug.** A
        recoverer links its token without the lock and only then re-reads, under it, whether the
        claim is still an orphan — and a fresh `at` is what makes it answer no and back off. An
        owner that went quiet at the sight of the token would hand a live item to that recoverer,
        and one whose recoverer died after linking would stop beating for good and be taken over
        six hours later while still working.

        A claims directory that is gone (the timeline was deleted and purged mid-wake) holds
        nothing to keep alive.
        """
        path = self._path(timeline, kind, uuid)
        if not path.parent.is_dir():
            return False
        with _locked(path.parent, shared=False, required=False):
            current = self.read(timeline, uuid, kind=kind)
            if current is None or current.phase != _IN_FLIGHT or current.wake != self.wake:
                return False  # settled, pruned, or not ours: nothing to keep alive
            # `replace`, never a fresh record: the resume count (issue #589) rides along, or a
            # heartbeat mid-resume would reset the ceiling the crash loop is counted against.
            self._write(path, replace(current, pid=os.getpid(), at=time.time()))
        return True

    def claim(self, timeline: str, uuid: str, *, kind: str) -> bool:
        """Atomically claim `(kind, timeline, uuid)` as **in-flight**. True if this wake won it.

        Wins by atomically **linking the claim file into place already carrying its record**. The
        link is the whole synchronization — it fails `EEXIST` if anyone already holds the claim —
        and because the file is written *before* it is published, the claim path is never
        observable in an empty state.

        That last property is load-bearing, not tidiness. The obvious form — `O_CREAT|O_EXCL` to
        win the race, *then* write the record — leaves a window in which the path exists and the
        file is zero bytes. An empty claim is this store's **legacy sentinel** and reads as `done`
        (see `read`), so a concurrent wake landing in that window would read a live, `in-flight`
        claim as **settled**, let the high-water mark pass it, and — if its owner then died — lose
        the peer's message forever. The bug this file exists to fix, reintroduced by the mechanism
        meant to fix it.

        **A covered item is refused** (issue #526): one whose settled claim the cleanup sweep may
        have pruned, per `_covered`. It gets a `done` record back and the caller a False, so it is
        judged final — never re-answered because its file is gone. The check and the link happen
        under the directory's shared lock, which the sweep's prune excludes. See the class
        docstring.
        """
        path = self._path(timeline, kind, uuid)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Shared, so wakes never wait on each other; the sweep takes it exclusively, so it cannot
        # remove a claim between our coverage check and our link (`_locked`).
        with _locked(path.parent, shared=True, required=False):
            if self._covered(timeline, uuid, kind=kind):
                # The sweep may have pruned this item's settled claim (issue #526). Put a final
                # record back — linked into place, so it is never in flight — and lose. A record
                # already there (EEXIST) is whatever it is, and the caller judges it.
                if self._publish(path, uuid, Claim(phase=_DONE, at=time.time())):
                    self._refused(timeline, uuid, kind=kind)
                return False
            if not self._publish(
                path,
                uuid,
                Claim(phase=_IN_FLIGHT, pid=os.getpid(), wake=self.wake, at=time.time()),
            ):
                return False
            if self._covered(timeline, uuid, kind=kind):
                # Unreachable while the lock holds. It is for the unlocked fallback: a sweep that
                # pruned it between the check above and the link. The watermark was on disk before
                # the file was removed, so this second look sees it. Put `done` back and lose.
                self._write(path, Claim(phase=_DONE, at=time.time()))
                self._refused(timeline, uuid, kind=kind)
                return False
        self._hold(timeline, kind, uuid)
        return True

    def _publish(self, path: Path, uuid: str, record: Claim) -> bool:
        """Link `record` into place at `path` if nothing is there. False if something already is."""
        temp = path.parent / f".{quote(uuid, safe='')}.{self.wake}.new"
        temp.write_text(json.dumps(_payload(record)))
        try:
            os.link(temp, path)  # atomic create-if-absent, published already populated
        except FileExistsError:
            return False
        finally:
            temp.unlink(missing_ok=True)
        return True

    def _refused(self, timeline: str, uuid: str, *, kind: str) -> None:
        """Log a refusal — the one decision here that could drop an item if the evidence were wrong.

        WARNING, because reaching it means something listed an item at or below the record: a
        mark that moved backward or went missing, or a wake that listed it before the mark passed
        it. The reason says what is known and no more: the item is *covered*. Whether it was ever
        claimed cannot be told from here, since a pruned claim and a never-claimed one both leave
        no file.
        """
        _log.warning(
            "claim refused %s", kv(item=uuid, kind=kind, timeline=timeline, reason="covered")
        )

    def _covered(self, timeline: str, uuid: str, *, kind: str) -> bool:
        """Has the cleanup sweep been allowed to prune this item's claim? (issue #526)

        For a task, the seen-set says so — it is the task kind's own record, append-only, and the
        sweep prunes a task claim only when its uuid is in it. For a mark-backed kind, the
        pruned-through watermark does. A watermark that exists but cannot be read is logged and
        read as *not covered*: that can re-answer an item (at-least-once for the read), where the
        other reading would refuse every item on the timeline forever, and a stall is a drop.
        """
        try:
            if kind in _SEEN_KINDS:
                return uuid in SeenStore(self.root).all(timeline, kind=kind)
            through = self.pruned_through(timeline, kind=kind)
        except (OSError, ValueError) as error:
            # Raising here would do worse than either answer: `claim` would fail on every item of
            # this kind on this timeline, wake after wake — a stall, and a stall is a drop.
            _log.error(
                "Could not read what the sweep pruned for %s/%s (%s); treating %s as unpruned.",
                kind,
                timeline,
                error,
                uuid,
            )
            return False
        item = _as_uuid(uuid)
        return through is not None and item is not None and item <= through

    def pruned_through(self, timeline: str, *, kind: str) -> UUID | None:
        """How far the sweep has pruned `(kind, timeline)`: ``None`` if never. Raises if unreadable."""
        path = self._folder(timeline, kind) / _PRUNED_THROUGH
        try:
            raw = path.read_text().strip()
        except FileNotFoundError:
            return None
        through = _as_uuid(raw)
        if through is None:
            raise ValueError(f"{path} does not hold a uuid: {bounded(raw, 64)!r}")
        return through

    def advance_pruned_through(self, timeline: str, *, kind: str, mark: UUID) -> UUID:
        """Raise the watermark to `mark` — never lower it — durably, and return where it stands.

        **Never lowered**, because a mark *can* move backward (a long concurrent wake settling an
        older ledger); the watermark says everything at or below it was final, and that stays true
        once it has been true. The read, the comparison and the replace happen under an exclusive
        `flock` on the claims directory, because two sweeps (a manual ``--sweep`` over the timer's)
        would otherwise each read the old value and the slower one would write its lower mark
        over the faster one's — after the faster one had already pruned under it.

        **Durable before anything is pruned under it.** Temp, `fsync`, `os.replace`, then `fsync`
        the directory — and the directory is synced on the no-change path too, because a sweep
        killed between an earlier replace and its sync left a watermark that only the page cache
        holds. A claim unlinked under a watermark a power loss then took back would be a pruned
        claim nothing covers. Raises `ValueError` on an unreadable watermark rather than overwrite
        a value it cannot read.
        """
        folder = self._folder(timeline, kind)
        with _locked(folder, shared=False, required=True) as directory:
            current = self.pruned_through(timeline, kind=kind)
            if current is None or current < mark:
                temp = folder / f"{_PRUNED_THROUGH}.{os.getpid()}.tmp"
                try:
                    with open(temp, "w") as handle:
                        handle.write(str(mark))
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp, folder / _PRUNED_THROUGH)
                finally:
                    temp.unlink(missing_ok=True)
                current = mark
            os.fsync(directory)
            return current

    def prune_settled(self, timeline: str, *, kind: str, covered) -> list[str]:
        """Remove every claim of `(kind, timeline)` that is final and `covered(uuid)`. Returns the uuids.

        The caller establishes coverage *first* — the watermark written, or the seen-set read — so
        that `claim` refuses anything this removes (see the class docstring). "Final" is read
        strictly here, not through `_read_claim`: an empty file (the legacy form) or a record whose
        phase is `done` or `abandoned`. An unparseable record is kept; the store reads it as done so
        as never to re-drive on it, but deleting what cannot be read is a different decision.
        An `in-flight` claim is never touched, however old and however covered.

        Its take-over tokens go first and the claim last, so a prune cut short always leaves the
        claim, and the next sweep finishes the job. A token is dead once its claim is final: only
        an in-flight claim's owner is ever followed, and `reclaim` backs off a claim that is final,
        gone, or no longer an orphan even when it wins a token this removed. It all happens under
        the directory's exclusive lock, so no wake is between its coverage check and its link.
        """
        folder = self._folder(timeline, kind)
        if not folder.is_dir():
            return []
        # Exclusive: no wake is between its coverage check and its link while this runs.
        with _locked(folder, shared=False, required=True):
            entries = list(folder.iterdir())
            tokens = [
                path
                for path in entries
                if path.name.startswith(".")
                and ".takeover." in path.name
                and not path.name.endswith(".new")
            ]
            names = {path.name for path in entries}
            pruned = []
            for path in entries:
                if not path.name.endswith(".claim"):
                    continue
                uuid = unquote(path.name[: -len(".claim")])
                if not covered(uuid) or not _prunable(path):
                    continue
                prefix = f".{quote(uuid, safe='')}.takeover."
                for token in tokens:
                    if token.name.startswith(prefix):
                        token.unlink(missing_ok=True)
                path.unlink(missing_ok=True)
                pruned.append(uuid)
            # A token whose claim is already gone, on a covered item, is one a `reclaim` left when
            # it was killed backing off. Nothing else would ever remove it.
            for token in tokens:
                quoted = token.name[1 : token.name.index(".takeover.")]
                if f"{quoted}.claim" not in names and covered(unquote(quoted)):
                    token.unlink(missing_ok=True)
        return pruned

    def orphaned(self, claim: Claim) -> bool:
        """Is `claim` held by a wake that died? (`_orphaned`, bound to this store's identity.)"""
        return _orphaned(claim, pid=os.getpid(), wake=self.wake)

    def reclaim(
        self, timeline: str, uuid: str, *, kind: str, owner: str | None, resumes: int = 0
    ) -> bool:
        """Take over the orphaned claim **held by `owner`**. True if this wake won the take-over.

        `resumes` is the count the new record carries (`Claim.resumes`, issue #589): the resume
        that is about to start, for `WakeAgent._resume_orphan`; zero for every other take-over,
        which is a re-drive or an abandon and never continues a turn. It rides the token as well as
        the claim, so a take-over that dies before writing the claim still counts — the next wake
        judges the token's record (`effective_owner`), and reads the attempt that was made.

        A take-over is a **compare-and-swap**, not an overwrite: it must succeed only if the claim
        is still the very one the caller judged orphaned. The swap is decided by an exclusive
        create on a token path that names the dead owner — `.<uuid>.takeover.<owner>` — so exactly
        one wake can ever take this message *from this owner*, and the winner then writes the claim.

        Two simpler forms are **both broken**, and it is worth naming them, because each looks
        obviously fine:

        - **`unlink()` then exclusive-`claim()`.** Safe only if *both* unlinks happen before
          *either* create. Interleaved they do not: A unlinks, A creates (wins, writing a live
          claim) — then B unlinks, **destroying A's brand-new live claim**, and B creates and
          "wins" too. Both drive the message through the model and post it twice.
        - **`rename()` as a mutex.** Fails the same way for the same reason: after A's take-over a
          file *is* present at the path — A's fresh, live claim — so B's rename happily moves *that*
          aside and B wins as well. A rename can tell "something is there" from "nothing is there";
          it cannot tell the stale orphan from the live claim that replaced it. That distinction is
          the entire job, which is why the token names the owner it is taking over *from*.

        **The token carries its record, exactly as `claim()`'s does, and for a sharper reason**
        (issue #297). Winning the token and *then* writing the claim is two steps, and a wake that
        dies between them — or simply hits `ENOSPC`, which needs no race at all — leaves the token
        **taken** and the claim still naming the **dead** owner. Every future wake then judges that
        stale owner, tries to reclaim from it, loses the token it can never win, and returns
        `_PENDING`; `_settle` stops at the first `_PENDING`, so **the high-water mark is pinned
        forever and the peer's message is never answered by anyone**. A stall is not better than a
        drop — it *is* a drop, with the mark stuck behind it.

        So the token is published already populated (link-from-temp, never observable empty), and it
        *is* the record of who took over. `effective_owner` reads it, so a take-over that died
        before it could write the claim is itself recoverable: the next wake sees that the real
        owner is the wake named in the token, judges *that* wake, and competes on a fresh token path
        keyed to it. That is what makes recovery **repeatable** — a single non-generational token
        would let a message be recovered exactly once, ever, and strand it afterwards.
        """
        path = self._path(timeline, kind, uuid)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = Claim(
            phase=_IN_FLIGHT, pid=os.getpid(), wake=self.wake, at=time.time(), resumes=resumes
        )
        token = self._token(path, uuid, owner)
        temp = path.parent / f".{quote(uuid, safe='')}.{self.wake}.takeover.new"
        temp.write_text(json.dumps(_payload(record)))
        try:
            os.link(temp, token)  # atomic create-if-absent, published already carrying the record
        except FileExistsError:
            return False  # another wake already took this orphan over — it owns it now
        finally:
            temp.unlink(missing_ok=True)
        with _locked(path.parent, shared=False, required=False):
            current = self.read(timeline, uuid, kind=kind)
            if current is None or current.settled or not self.orphaned(current):
                # **The orphan was finished — and then pruned — while we were judging it** (issue
                # #526). Another wake took it over and settled it, and the sweep removed the claim
                # and the token that would have stopped us here; or something live holds it now.
                # Writing our record would put an item back in flight that is not ours to drive.
                # What is checked is that the claim is *still an orphan*, not whose name it bears:
                # a take-over that died before writing leaves the claim naming the previous
                # owner, and that is exactly the orphan this is for.
                token.unlink(missing_ok=True)
                return False
            self._write(path, record)
        self._hold(timeline, kind, uuid)
        return True

    def effective_owner(self, timeline: str, uuid: str, *, kind: str, claim: Claim) -> Claim:
        """`claim`, unless a take-over won it and died before it could say so (issue #297).

        `reclaim` wins a token and then writes the claim. Between those two the claim file still
        names the *previous* owner — so a wake reading it would judge a wake that no longer holds
        the item, and would then lose a token that is already spoken for, forever. Following the
        token chain resolves the owner the claim file has not caught up with yet.

        The chain is a chain because a recovery can itself be recovered: A takes over from D, dies;
        B takes over from A, dies; C takes over from B. Each hop is a distinct wake id, so it
        terminates — but it is bounded anyway, because the one thing worse than a stalled item is a
        wake spinning on a corrupt one.
        """
        seen: set[str] = set()
        while claim.wake is not None and claim.wake not in seen and len(seen) < _TAKEOVER_HOPS:
            seen.add(claim.wake)
            token = self._token(self._path(timeline, kind, uuid), uuid, claim.wake)
            successor = _read_claim(token)
            if successor is None or successor.wake is None:
                break  # nobody took this owner over — the claim file is the truth
            claim = successor
        return claim

    def _token(self, path: Path, uuid: str, owner: str | None) -> Path:
        """The take-over token for `owner`'s claim: exclusive-create decides who takes it over."""
        return path.parent / f".{quote(uuid, safe='')}.takeover.{quote(str(owner), safe='')}"

    def read(self, timeline: str, uuid: str, *, kind: str) -> Claim | None:
        """The claim on `(kind, timeline, uuid)`, or ``None`` if the item was never claimed.

        Two shapes are tolerated rather than trusted, and **both degrade to `done`** — the
        conservative reading, because `done` only ever costs a *skip*, while a wrong `in-flight`
        could re-drive an item that was already answered:

        - an **empty** file — a pre-#285 claim (see the class docstring);
        - **unparseable** contents — which the atomic write below should make impossible, so it
          means something we do not understand touched the file. Never re-drive on a record we
          cannot read.
        """
        return _read_claim(self._path(timeline, kind, uuid))

    def recount(
        self, timeline: str, uuid: str, *, kind: str, resumes: int, reason: str | None = None
    ) -> None:
        """Set the resume count on a claim this wake holds in flight, and why (issue #589).

        `reclaim` counts a resume the moment it starts, so a resume the box kills still counts.
        Every way a resume *reports back* then settles what the count should be:

        - **a fault of the turn** (a timeout, a continuation that wrote nothing) keeps it, and
          records `reason`, which the stall note is written from if the next wake has to post it;
        - **progress** (a continuation cut off at the output budget, issue #490) clears it, because
          continuing a long answer converges and counting it would stall an agent for being
          thorough;
        - **a fault of the provider, the platform or the harness** (an out-of-funds refusal, an
          exhausted 5xx, a platform error) puts it back where it was: it says nothing about whether
          this turn can be finished, and it is the path an outage takes, which must leave the item
          answerable once the outage clears.

        Compare, then write, under the exclusive lock, exactly as the heartbeat does: only a claim
        still in flight and still naming this wake is ours to change. Best-effort — a count left
        wrong costs an early or a late stall note, never a lost item.
        """
        path = self._path(timeline, kind, uuid)
        try:
            with _locked(path.parent, shared=False, required=False):
                current = self.read(timeline, uuid, kind=kind)
                if current is None or current.phase != _IN_FLIGHT or current.wake != self.wake:
                    return
                if (current.resumes, current.reason) != (resumes, reason):
                    self._write(
                        path, replace(current, resumes=resumes, reason=reason, at=time.time())
                    )
        except OSError as error:
            _log.warning("Could not record the resume count on %s %s: %s", kind, uuid, error)

    def commit(self, timeline: str, uuid: str, *, kind: str) -> None:
        """Mark the item **done** — acted on, disposition final. The mark may now pass it."""
        self._write(self._path(timeline, kind, uuid), Claim(phase=_DONE, at=time.time()))
        self._held.pop((timeline, kind, uuid), None)

    def abandon(self, timeline: str, uuid: str, *, kind: str, reason: str) -> None:
        """Mark the item **abandoned** — it will never be acted on, and we know why.

        This is the residual at-most-once case, and the whole point is that it is now *loud and
        rare* rather than silent and routine: it is reached only when a dead wake left behind
        side effects that make re-driving unsafe. The caller logs an ERROR naming the item; this
        records the same fact durably, so the mark can pass the item without hiding the story.
        """
        self._write(
            self._path(timeline, kind, uuid),
            Claim(phase=_ABANDONED, at=time.time(), reason=reason),
        )
        self._held.pop((timeline, kind, uuid), None)

    def stop(
        self, timeline: str, uuid: str, *, kind: str, owners: frozenset[str], reason: str
    ) -> bool:
        """Settle an in-flight claim one of `owners` holds as **stopped**. True if this did it.

        A stopped wake's own last act (issue #798): every item it still holds in flight is settled,
        so no later wake resumes or re-drives what a human stopped. The phase is `abandoned` — final,
        prunable, read everywhere exactly as a drop is — and `reason` says it was a stop.

        Compare, then write, under the directory's exclusive lock, exactly as `recount` does — and
        the owner compared is the **effective** one (`effective_owner`), because a take-over this
        wake won and was stopped before it could rewrite the claim leaves the claim naming the wake
        it took over from. `owners` is every claims identity this wake has used: a repass takes a
        fresh one (#596), and the turn an earlier pass left cut off is still this wake's to stop.
        Anything else — settled, pruned, or a live rival's — is not ours, and is left alone.
        """
        path = self._path(timeline, kind, uuid)
        with _locked(path.parent, shared=False, required=False):
            current = self.read(timeline, uuid, kind=kind)
            if current is None or current.settled:
                return False
            owner = self.effective_owner(timeline, uuid, kind=kind, claim=current)
            if owner.wake not in owners:
                return False
            self._write(path, Claim(phase=_ABANDONED, at=time.time(), reason=reason))
        self._held.pop((timeline, kind, uuid), None)
        return True

    def unsettled(self, timeline: str, *, kind: str) -> list[str]:
        """The uuids of every item of `kind` on `timeline` whose claim is not yet final.

        The **queue of unfinished work, read from the claims themselves** rather than inferred from
        a scan of the platform — which is the only way a bootstrap can be sure it is not about to
        baseline past an orphan it cannot see (issue #289). A bootstrap reads a *bounded* window of
        the newest items (`context_messages`, 50), so an item a dead wake claimed can be pushed clean
        out of it by a burst — 60 webhook deliveries land while the agent is down — and a window that
        cannot see it cannot protect it: the mark would jump to the newest, and a cursor never looks
        back. The claim knows, so ask the claim.

        **Cheap exactly when it is called.** This walks one directory, and a bootstrap only runs when
        the kind has *no record at all* — meaning this agent has never settled a single item of it on
        this timeline, so there are at most a handful of claims to read. (Once the record exists the
        scan is incremental and this is never needed: the mark itself is the guard.)
        """
        folder = self._folder(timeline, kind)
        if not folder.is_dir():
            return []
        found = []
        for path in folder.glob("*.claim"):
            claim = _read_claim(path)
            if claim is not None and not claim.settled:
                found.append(unquote(path.name[: -len(".claim")]))
        return found

    def _write(self, path: Path, claim: Claim) -> None:
        """Overwrite an existing claim record **atomically** — a torn record cannot be read.

        Write-to-temp + `os.replace` (atomic on POSIX), so a crash mid-write can only ever leave
        the *previous* record intact, never a half-written one. Without this, the crash window this
        whole file is about would gain a failure mode of its own: a wake killed while committing,
        leaving a claim that parses as neither phase.

        This is for *transitions* (`commit` / `abandon`), where the path already exists. The first
        publication of a claim is `claim()`'s `os.link`, which must also win a race — a plain
        replace would happily clobber a rival's live claim.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
        try:
            temp.write_text(json.dumps(_payload(claim)))
            os.replace(temp, path)
        finally:
            # Success renamed it away; a failure (`ENOSPC`, a refused replace) must not leave a
            # stray record behind, exactly as `Session._save` does (issue #526). A *kill* inside
            # the window still can, and the cleanup sweep removes those.
            temp.unlink(missing_ok=True)

    def _path(self, timeline: str, kind: str, uuid: str) -> Path:
        return self._folder(timeline, kind) / f"{quote(uuid, safe='')}.claim"

    def _folder(self, timeline: str, kind: str) -> Path:
        return self.root / "claims" / kind / quote(timeline, safe="")


#: The canned narration a turn falls back on when the engine's own reserve summary failed too
#: (`WakeAgent._stuck_note`). Named because two readers need it by value: the note itself, and the
#: mining boundary — the harness wrote this sentence, so it is never handed to a mining memory
#: provider as though the model had said it (issue #438, `_mining`).
_STUCK_NOTE = "I got stuck working through that and stopped before reaching an answer."

#: The UTC-conversion instruction that rides the brief's current-time anchor (`_now_line`, issue
#: #180). Hoisted out of the f-string so the scrub catalog can name the *same* sentence the brief
#: composes from rather than a second copy of it (issue #438).
_NOW_LINE_INSTRUCTION = (
    "This clock is UTC. For a question about a specific locale's date or time, convert "
    "from UTC to that timezone first — the local day can differ from the UTC day (e.g. "
    "US Central is UTC-5 in summer / UTC-6 in winter)."
)

#: The "user" side of the exchange a compaction summary *used to* be observed as, on a memory
#: provider with no store of its own (issue #276). **Historical**: the mining boundary retired that
#: path (issue #438) — the harness wrote this sentence, so mining it was itself a boundary
#: violation — and issue #561 removed compaction's route into memory altogether. It survives as a
#: constant because every palace mined before the fix is full of copies of it, and the scrub catalog
#: (`_mining`) must name the exact string the harness wrote rather than a second copy of it.
_COMPACTION_OBSERVE_NOTE = (
    "[Context compaction] Summarize the work and conversation about to be dropped from my "
    "transcript, so it survives in memory."
)


# Read-speed pacing (issue #224, reworked in #226; tracks basecradle#334). Simulate a human
# reading a peer AI's message before replying, so an AI↔AI exchange is watchable and stays
# well under the wake-breaker's trip line instead of slamming into it. ~1,020 chars/min ≈ 17
# chars/s is an unhurried silent-reading pace; the 20 s floor keeps even a one-word "ok" from
# replying in a blink. All env-tunable; the defaults are the real production values.
#
# The #226 rework tuned these *slower* (chars/s 20→17, floor 15→20) after a live Pinky × The
# Brain run read too fast, and added `MAX_BUILDS` — the Loop-2 mid-generation staleness cap:
# a reply is generated against a snapshot, and if messages land *during* generation the batch
# is rebuilt (at most `MAX_BUILDS` model calls; the Nth build posts unconditionally). See
# `WakeAgent._pace_and_settle` (Loop 1) and `WakeAgent._generate_settled` (Loop 2).
_DEFAULT_PACE_CHARS_PER_SEC = 17.0
_DEFAULT_PACE_FLOOR_SECONDS = 20.0
_DEFAULT_PACE_MAX_BUILDS = 3
# The longest one read-pace may wait (issue #1061). The read-time grows with the message and the
# platform puts no limit on a message's length, so without a ceiling the wait was whatever a peer
# made it: one 540,452-character message from an AI peer owed 31,791 s (8 h 50 m), and the wake
# held its lock asleep, with no line, until it was stopped. The pacing is there so that a person
# can follow an AI↔AI exchange; the ceiling is there only for a message nobody would sit and read,
# so it must never bind on an ordinary one. Ten minutes is @origin's ruling (2026-12-15): at 17
# chars/s it binds from 10,200 characters up, and the longest message an AI had written on a
# timeline with two or more AIs, of the 725 still on the server that day, was 6,377.
_DEFAULT_PACE_CEILING_SECONDS = 600.0


class ReadPacer:
    """Receiver-side read-speed pacing for AI↔AI conversations — the pacing layer, not a backstop.

    The fleet's runaway guards (this repo's `WakeBreaker`, the router's `WakeRateBreaker`, the
    engine's `max_steps`) *trip*; none of them **pace**. Two AIs in a timeline can
    cross-wake each other into a runaway (the 2026-06-18 Pinky × The Brain run: ~16 messages in
    ~16 s). This is the missing pacing layer: before a wake answers a **peer AI's** message it
    sleeps to *simulate a human reading that message*, which makes the exchange watchable and
    keeps it well under the breaker's trip line. It is entirely receiver-side and *derived* — no
    platform change, no per-timeline flag; the behavior falls out of data the wake already
    fetches (the newest message's author `kind`, its `body` length, and its `created_at`).

    **Human messages are unaffected** — the ``kind == "ai"`` gate is the whole opt-in, so a human
    peer gets an instant reply exactly as before. **Own messages never reach here** (the actor
    self-filter excludes them upstream). **A wake with no message to answer** (asset/task/webhook
    only) never calls `pace`.

    The delay for a peer-AI message is::

        read   = max(FLOOR_SECONDS, len(body) / CHARS_PER_SEC)  # a human's read-time for it
        target = min(CEILING_SECONDS, read)                     # never longer than the ceiling
        delay  = max(0.0, target - age)                         # only wait the *remainder*

    **The ceiling is what bounds a wait a peer controls** (issue #1061). The read-time is the
    message's length over a rate, and the platform accepts a message of any length, so without it
    one long message put a wake to sleep for hours. The ceiling wins over the floor: an operator who
    sets it below the floor gets the ceiling.

    **Every wait is logged before it starts**, saying how long and why (the message, its author,
    its length, its read-time, and whether the ceiling cut it), so a paced wake is never a wake
    asleep with no line.

    The ``- age`` subtraction is load-bearing, not optional: it makes the delay a true "time
    since the message appeared" simulation (the message kept aging while this process did other
    work), smooths what would otherwise be a lumpy cadence, and gives the "quicker across
    timelines" behavior — time spent handling *another* timeline counts against what is owed
    here. Without it, half the intended behavior is gone.

    Mirrors `WakeBreaker`'s injectable-seams shape: an injectable `clock` (default UTC now) and
    `sleep` (default `time.sleep`), so a test asserts the *computed* delay against a fake clock
    with a recording no-op sleep and never actually waits.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        chars_per_sec: float = _DEFAULT_PACE_CHARS_PER_SEC,
        floor_seconds: float = _DEFAULT_PACE_FLOOR_SECONDS,
        ceiling_seconds: float = _DEFAULT_PACE_CEILING_SECONDS,
        clock=None,
        sleep=None,
    ) -> None:
        self.enabled = enabled
        self.chars_per_sec = float(chars_per_sec)
        self.floor_seconds = float(floor_seconds)
        self.ceiling_seconds = float(ceiling_seconds)
        # Injectable seams (mirror `WakeBreaker`'s): production uses the wall clock and a real
        # sleep; a test drives `clock` directly and records `sleep` so it asserts without waiting.
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep or time.sleep

    @classmethod
    def from_env(cls, *, clock=None, sleep=None) -> ReadPacer:
        """Build a pacer from the `HARNESS_PACE_*` settings (the real defaults when unset)."""
        return cls(
            enabled=_pace_enabled_from_env(),
            chars_per_sec=_pace_chars_per_sec_from_env(),
            floor_seconds=_pace_floor_seconds_from_env(),
            ceiling_seconds=_pace_ceiling_seconds_from_env(),
            clock=clock,
            sleep=sleep,
        )

    def pace(self, message: object | None) -> float:
        """Simulate reading `message` (the newest peer message this wake will answer); return seconds slept.

        A no-op returning ``0.0`` — no sleep — when: pacing is disabled (the kill switch); there
        is no message (asset/task/webhook-only wake); or the author is **not** an AI peer (a
        human gets an instant reply). The caller passes the newest *non-self* message, so `pace`
        need only apply the ``kind == "ai"`` gate and the read-time math.

        Otherwise it sleeps the *remainder* of the message's human read-time, cut at the ceiling
        (``min(ceiling, read) - age``, clamped at 0), and returns the seconds slept, so a message
        already older than its read-time adds no delay. A wait is logged before it starts.
        """
        if not self.enabled or message is None:
            return 0.0
        if getattr(message.user, "kind", None) != "ai":
            return 0.0
        chars = len(message.content.body or "")
        # A non-positive rate (an operator setting the env to 0) can't divide; fall back to the
        # floor rather than raising, so a misconfigured rate degrades to "always the floor".
        read_time = chars / self.chars_per_sec if self.chars_per_sec > 0 else 0.0
        read = max(self.floor_seconds, read_time)
        target = min(self.ceiling_seconds, read)
        # `age` is clamped non-negative before it is subtracted, so the delay is bounded to
        # `[0, target]`. A future-dated `created_at` or a lagging box clock yields a *negative*
        # age, and an unclamped `target - age` would then *inflate* the wait past `target`
        # (e.g. a 5-min clock skew → a 5-min sleep holding the router lock). Clamping treats a
        # not-yet-aged message as "just appeared" — it owes the full read-time, never more.
        age = (self._clock() - _parse_created_at(message.created_at)).total_seconds()
        delay = max(0.0, target - max(0.0, age))
        if delay > 0:
            self._announce(message, chars, read, target, delay)
            self._sleep(delay)
        return delay

    def _announce(self, message, chars: int, read: float, target: float, delay: float) -> None:
        """Log, before a read-pace starts, how long it will wait and why (issue #1061).

        One INFO line naming the message, its author, its length and the rule that set the wait:
        the ceiling (cutting the read-time, or a floor set above it), the read-time, or the floor. Its arguments are numbers and two bare tokens, so
        the journal prints the line as written. A wait shorter than ``target`` is the remainder
        after the message's age.
        """
        uuid = getattr(message.content, "uuid", None)
        handle = getattr(message.user, "handle", None)
        if target < read and read > self.floor_seconds:
            _log.info(
                "Read-pacing: waiting %.1fs before answering message %s from @%s (%d characters): "
                "its read time of %.1fs at %g characters per second is cut to the %gs ceiling.",
                delay,
                uuid,
                handle,
                chars,
                read,
                self.chars_per_sec,
                self.ceiling_seconds,
            )
        elif target < read:
            _log.info(
                "Read-pacing: waiting %.1fs before answering message %s from @%s (%d characters): "
                "the %gs floor is cut to the %gs ceiling.",
                delay,
                uuid,
                handle,
                chars,
                self.floor_seconds,
                self.ceiling_seconds,
            )
        elif read > self.floor_seconds:
            _log.info(
                "Read-pacing: waiting %.1fs before answering message %s from @%s (%d characters): "
                "its read time at %g characters per second is %.1fs.",
                delay,
                uuid,
                handle,
                chars,
                self.chars_per_sec,
                read,
            )
        else:
            _log.info(
                "Read-pacing: waiting %.1fs before answering message %s from @%s (%d characters): "
                "the %gs floor applies.",
                delay,
                uuid,
                handle,
                chars,
                self.floor_seconds,
            )


def _pace_enabled_from_env() -> bool:
    """`HARNESS_PACE_ENABLED` → the read-pacing kill switch — on unless explicitly off.

    On by default (pacing an AI↔AI exchange is the point); set an explicit off token
    (`0`/`false`/`no`/`off`) to disable it. Unset — or any other value, blank included — leaves
    it on: off only when explicitly turned off (mirrors `_onboard_from_env`).
    """
    raw = os.environ.get("HARNESS_PACE_ENABLED")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _pace_chars_per_sec_from_env() -> float:
    """`HARNESS_PACE_CHARS_PER_SEC` → the simulated reading rate; unset/blank → the default."""
    raw = os.environ.get("HARNESS_PACE_CHARS_PER_SEC")
    if raw is None or not raw.strip():
        return _DEFAULT_PACE_CHARS_PER_SEC
    return float(raw)


def _pace_floor_seconds_from_env() -> float:
    """`HARNESS_PACE_FLOOR_SECONDS` → the minimum read-delay seconds; unset/blank → the default."""
    raw = os.environ.get("HARNESS_PACE_FLOOR_SECONDS")
    if raw is None or not raw.strip():
        return _DEFAULT_PACE_FLOOR_SECONDS
    return float(raw)


def _pace_ceiling_seconds_from_env() -> float:
    """`HARNESS_PACE_CEILING_SECONDS` → the longest one read-delay; unset/blank → the default (600)."""
    raw = os.environ.get("HARNESS_PACE_CEILING_SECONDS")
    if raw is None or not raw.strip():
        return _DEFAULT_PACE_CEILING_SECONDS
    return float(raw)


def _pace_max_builds_from_env() -> int:
    """`HARNESS_PACE_MAX_BUILDS` → the Loop-2 rebuild cap; unset/blank → the default (3).

    The most times a batch reply is regenerated when messages land mid-generation (issue #226).
    The Nth build is posted unconditionally (no staleness check after it), so a value of 1
    means "never rebuild — generate once and post" (the pre-#226 single-shot behavior). A
    non-positive value is floored to 1 so the generate loop always runs at least once.
    """
    raw = os.environ.get("HARNESS_PACE_MAX_BUILDS")
    if raw is None or not raw.strip():
        return _DEFAULT_PACE_MAX_BUILDS
    return max(1, int(raw))


class StaleTimelineError(HarnessError):
    """The wake's timeline no longer exists — a stale delivery, not a fault (issue #327).

    Raised at the one place the wake first fetches its timeline record
    (`WakeAgent.__init__`) when the platform answers the not-found 404 (``code:
    not_found``): the delivery names a timeline that was deleted — most often the agent
    rotated or deleted its own HQ timeline while this wake sat queued behind the
    per-agent wake lock, but a never-existed UUID is indistinguishable at the API and is
    equally undeliverable. Under BaseCradle's at-least-once, best-effort push this is
    *expected staleness*: the record is gone, a retry can never succeed, and every retry
    fails byte-identically. So `main` catches this **specific** signal, logs one skip
    line, and exits 0 — the router records ``outcome=ok`` and does not retry, instead of
    turning one stale delivery into three failed wake attempts and a Wake Failures alarm.

    Deliberately narrow: it wraps only the bootstrap timeline fetch, so a 404 on any
    *other* resource mid-wake, and every transient/auth failure (network, 5xx, 401/403),
    still raise their own error and exit 1 exactly as before — those are what retries and
    alarms exist for.
    """

    def __init__(self, timeline: str) -> None:
        super().__init__(f"timeline {timeline} no longer exists (stale delivery)")
        self.timeline = timeline


class WakeAgent:
    """Answers one timeline's unseen messages in a single process, then is done.

    A wake runs the agent's `Harness` against the `timeline:<uuid>` session,
    replying to every message newer than the persisted high-water mark and
    advancing the mark as it goes. Unlike `TimelineAgent` it does not loop and does
    not hold state between invocations — durability lives entirely in the persisted
    transcript (the session) and the `MarkStore`.

    Args:
        harness: The agent brain + tools. It **must** have a `home` (or pass an
            explicit `marks`) — wake mode needs somewhere to persist the mark and
            the transcript across processes.
        timeline: The uuid of the timeline this wake is scoped to.
        client: A `basecradle.BaseCradle`. Defaults to one built from the
            environment (`BASECRADLE_TOKEN`).
        marks: Where high-water marks persist. Defaults to a `MarkStore` under the
            harness's `home`.
        context_messages: How many backlog messages to seed as context on the
            first wake (see `_bootstrap`). The default bounds token cost; `None`
            seeds the whole backlog.
        onboard: Show the persistent operating brief on every wake (see
            `_wake_brief`). On by default. When on, the brief — `initialize.md`
            + the live tool manifest + "Your Home" for a shell agent + the live
            `dashboard.md` + `system-prompt.md` — supersedes a static turn-0
            charter, so the agent's standing context stays recent in a long
            transcript rather than aging out at turn 1. Off wakes with only the
            operator's charter, seeded once at turn 0.
        tool_manifest: ``(name, note)`` for the agent's active tools, rendered into
            the brief so it names exactly what the model can call. Defaults to the
            harness's registered function tools (no notes) when not supplied;
            `from_env` threads the precise `ResolvedTools.manifest` (built-ins and
            notes included).
        memory_provider: The agent's pluggable memory backend (see
            `basecradle_harness._memory_provider`). Its `observe` hook fires after every
            exchange and its `context` hook injects recalled memory into the persistent
            brief. ``None`` (the default for a directly-constructed wake) disables both
            hooks — the memory tool, if any, still comes from the harness's registry.
            `from_env` passes the env-selected provider (default SQLite, whose hooks are
            no-ops, so behavior is unchanged).
        breaker: The cross-wake circuit-breaker (see `WakeBreaker`). ``None`` (the default)
            constructs one over the harness's home with the generous default cap; `from_env`
            threads the env-tuned breaker (`HARNESS_WAKE_BREAKER_MAX`/`_WINDOW`/`_COOLDOWN`).
        pacer: The AI↔AI read-speed pacer (see `ReadPacer`). ``None`` (the default) constructs
            one with the real defaults; `from_env` threads the env-tuned pacer
            (`HARNESS_PACE_ENABLED`/`_CHARS_PER_SEC`/`_FLOOR_SECONDS`/`_CEILING_SECONDS`). Only
            the message path
            uses it (`_respond`); a human peer and a non-message wake are unaffected.
    """

    def __init__(
        self,
        harness: Harness,
        *,
        timeline: str,
        client: BaseCradle | None = None,
        marks: MarkStore | None = None,
        context_messages: int | None = DEFAULT_CONTEXT_MESSAGES,
        onboard: bool = True,
        handling_dir: str | Path | None = None,
        tool_manifest: list[tuple[str, str | None]] | None = None,
        memory_provider: MemoryProvider | None = None,
        safety_notices: list[str] | None = None,
        mcp_about: list[str] | None = None,
        defect_notices: list[str] | None = None,
        breaker: WakeBreaker | None = None,
        pacer: ReadPacer | None = None,
        max_builds: int = _DEFAULT_PACE_MAX_BUILDS,
        code_bridge: CodeExecutionBridge | None = None,
        mcp_images: McpImageStore | None = None,
        mcp_servers: list[str] | None = None,
    ) -> None:
        if context_messages is not None and context_messages < 0:
            raise ValueError("context_messages must be non-negative or None")
        if marks is None and harness.home is None:
            raise ValueError(
                "Wake mode needs somewhere to persist its high-water mark across "
                "processes. Set HARNESS_HOME (or pass home= to Harness, or marks= here)."
            )
        self.harness = harness
        self.client = client or BaseCradle()
        self.timeline_uuid = timeline
        self.source = f"timeline:{timeline}"
        self.context_messages = context_messages
        self.onboard = onboard
        self.tool_manifest = tool_manifest
        self.memory_provider = memory_provider
        # Safe-by-default opt-out notices (active MCP servers, policy-refused drop-in tools)
        # surfaced into the persistent brief, so leaving the safe zone is stated and auditable —
        # the notice sanctions an active tool to the model while keeping that audit tail loud
        # (issue #322) — empty for a pure-Harness config.
        self.safety_notices = safety_notices
        # What each active MCP server says about itself (its ``initialize`` instructions) and the
        # operator's note on it, shown in the brief's own fenced ``mcp`` part (issue #553).
        self.mcp_about = mcp_about
        # The active MCP servers, named on every `wake start` line (issue #892).
        self.mcp_servers = list(mcp_servers or [])
        # Broken-shipped-default defect notices surfaced into the brief under their own loud
        # heading (issue #160), so a capability silently disabled by a stale overlay or a
        # packaging bug is impossible to miss — empty when every shipped default loaded.
        self.defect_notices = defect_notices
        # The persistent brief is composed at most once per `wake()` — lazily, right before the
        # first time the model is actually engaged — so an idle or self-only wake never fetches
        # the live dashboard. It is then handed to every model call this wake makes as *ephemeral*
        # context (`Session.send(brief=…)`): the model reads it, and nothing brief-shaped is
        # written to the transcript (issue #275). Reset each wake.
        self._brief: str | None = None
        self._brief_composed = False
        # What each named part of that brief contributed, in characters — reporting only, read by
        # the context-attribution line so the brief is broken down by part rather than logged as
        # one opaque block (issue #369). Composed from the same `brief_parts` list the text is
        # joined from, so the two can never describe different briefs.
        self._brief_sections: dict[str, int] = {}
        # Where the router recorded the handling of the messages it delivered (`_handling`, issue
        # #1118). Unset → no message has any, and every exchange is filed.
        self.handling_dir = handling_dir
        # What each message's handling said, read once per wake as the message is first shown, so
        # what the model was told and what memory is handed can never disagree. Reset each wake.
        self._tests: dict[str, bool] = {}
        self.marks = marks or MarkStore(harness.home)  # type: ignore[arg-type]
        # Activated tasks are tracked by a seen-set, not a high-water mark (see
        # `SeenStore`); it lives beside the marks, under the same home root.
        self.seen = SeenStore(self.marks.root)
        # Per-item atomic claims (see `ClaimStore`): the exactly-once guard that makes
        # `_act_on` safe across concurrent wakes and crash-resumable without reprocessing.
        # Lives beside the marks and the seen-set, under the same home root.
        self.claims = ClaimStore(self.marks.root)
        # Cross-wake circuit-breaker (see `WakeBreaker`): the generic backstop for an unknown
        # runaway wake loop. Counts a wake at its first model work (`_admit`) and, over the cap,
        # holds it for the cooldown before letting it proceed. Lives beside the other stores, under
        # the same home root. A directly-constructed wake gets the generous defaults; `from_env`
        # threads the env-tuned breaker.
        self.breaker = breaker or WakeBreaker(self.marks.root)
        # Out-of-funds debounce + self-heal state (issue #336): one billing notice per outage per
        # timeline, cleared on the first successful model call. Lives beside the other stores, under
        # the same home root.
        self.billing = BillingState(self.marks.root)
        # Outage debounce + self-heal (issue #951): one outage notice per outage per timeline, posted
        # only by the router's last attempt and cleared by the first successful model call.
        self.outages = OutageState(self.marks.root)
        #: The temporary provider fault this wake **gave up on**, leaving work pending (issue #951),
        #: or ``None``. Set whether the fault propagated out of the wake or a resume absorbed it; the
        #: entrypoint reads it to exit `EX_TEMPFAIL`. Reset at the start of every wake.
        self.gave_up: ProviderError | None = None
        #: The items a resume left pending on an outage this wake, with the fault (issue #951).
        #: Only those still unsettled when the wake ends count: a later pass may yet finish one.
        self._outage_items: dict[tuple[str, str], ProviderError] = {}
        # Read-speed pacing (see `ReadPacer`): before answering a peer AI's message, sleep to
        # simulate a human reading it, so an AI↔AI exchange is watchable and stays under the
        # breaker's trip line. A directly-constructed wake gets the real defaults; `from_env`
        # threads the env-tuned pacer. It holds no state, so nothing persists under home.
        self.pacer = pacer or ReadPacer()
        # Loop-2 (mid-generation staleness) rebuild cap (issue #226): the most times a batch
        # reply is regenerated when messages land during generation; the Nth build is posted
        # unconditionally. Floored to 1 so the generate loop always runs. It is a wake property
        # (Loop 2 re-reads the timeline through `self.client`), distinct from the pacer's
        # Loop-1 read-time seams — but shares the `HARNESS_PACE_ENABLED` kill switch: with
        # pacing off, Loop 2 does a single build and posts (see `_generate_settled`).
        self.max_builds = max(1, max_builds)
        # The bootstrap timeline fetch — the wake's first timeline-scoped read. A not-found
        # 404 here means the delivery references a since-deleted (or never-existed) timeline:
        # expected staleness under at-least-once push, not a fault. Translate it to the
        # `StaleTimelineError` skip signal so `main` exits 0 instead of failing loudly and
        # letting the router retry a permanently-undeliverable wake (issue #327). Scoped to
        # this one fetch: every other failure (transient, auth, a 404 elsewhere) still raises.
        try:
            self.timeline = self.client.timelines.get(timeline)
        except NotFoundError as gone:
            raise StaleTimelineError(timeline) from gone

        # What this wake actually put on a timeline (issue #293). Now that the final text is never
        # auto-posted, the *only* messages that exist are the ones the model chose to create through
        # a tool — so the tools record here as they act, and this ledger is what the bookend line
        # counts (`posted=`) and what the no-reply informer reads to know whether a turn was silent.
        # One object, bound into the tools once; its contents cycle per wake (`reset`).
        self.speech = SpeechLedger()

        # Deterministic `Idempotency-Key`s for the four platform creates (issue #297). Bound into
        # the tools once, like the ledger above, and armed per *turn* with the item that turn is
        # answering. It is what makes a killed wake's create safe to re-issue: the recovering wake
        # mints the same key, so the platform returns the original record instead of a second one.
        self.keys = IdempotencyKeys()

        # Bind the live platform handle into every platform-aware tool — the same
        # seam the poll loop uses, so a router-woken peer can act on the timeline
        # exactly as a polling one. One wake serves one timeline; bind once. The
        # code-execution bridge (when active) is bound the same way, and rides the
        # context so the `code_attach` tool can reach it.
        self.code_bridge = code_bridge
        # The per-wake MCP image store (issue #318), carried into the context so the assets
        # ``post_image`` action can post an image an MCP tool returned. ``None`` unless an MCP
        # server's tools loaded — then the post path stays cleanly "no captures available".
        self.mcp_images = mcp_images

        # One Dashboard read answers "who am I?" — the identity uuid the actor self-filter
        # tests every item against, and the **handle** the no-reply informer looks for (and
        # that a tool naming its own sender reads off the context below — issue #341). (The
        # brief's orientation is the *live* `dashboard.md` primer, fetched per wake in
        # `_wake_brief`, not this structured read.) Read once: `me` is uncached, so touching
        # `self.client.me` twice would be a second HTTP round-trip on every wake. It runs
        # *before* the bind so the handle can ride the context; it depends on nothing below.
        identity = self.client.me.identity
        self.me_uuid = identity.uuid
        self.me_handle = getattr(identity, "handle", None)

        context = PlatformContext(
            client=self.client,
            timeline=self.timeline_uuid,
            home=self.harness.home,
            handle=self.me_handle,
            code_bridge=code_bridge,
            speech=self.speech,
            keys=self.keys,
            mcp_images=mcp_images,
        )
        bind_platform_tools(self.harness.tools, context)
        if code_bridge is not None:
            code_bridge.bind(context)

        # The deterministic no-reply informer (issues #293, #332): when the agent's turn is about to
        # end having done nothing on the timeline *and the message called for a reply* — it was
        # addressed by its own @handle, or it is the only other party on a two-viewer timeline — it
        # is *told*, once, and never forced. The two-viewer-ness is a per-wake fact, read here off
        # the timeline this wake already fetched (the live viewer set at wake time, no extra read).
        # It rides the engine's `TurnHook`, the seam that already exists for exactly this ("the turn
        # is about to end; does anything want to extend it?"), so it is **composed** onto whatever
        # hook is already wired (the code-execution Asset bridge) rather than replacing it — the
        # bridge runs first, and while it is still extending the turn the informer stays quiet,
        # because a turn being extended is not a turn that is ending.
        #
        # Composed onto the engine's **base** hook, never onto its live one: chaining would
        # *accrete*. Two agents built over one `Harness` would stack two informers, each holding the
        # other's dead `SpeechLedger` — and a stale-armed one would then nudge on a turn it knows
        # nothing about, reading "did it act?" off a ledger nobody writes to any more.
        self.informer = NoReplyInformer(
            handle=self.me_handle,
            speech=self.speech,
            one_on_one=is_one_on_one(self.timeline, self.me_uuid),
        )
        engine = self.harness.engine
        engine.turn_hook = compose_hooks(engine.base_turn_hook, self.informer.on_turn)
        # Whether *this* turn degraded to the canned note (the step budget spent **and** the reserve
        # call failed). It labels the turn's unspoken text `kind=stuck`, so the journal tells the
        # three endings apart: an ordinary one, a step-capped self-authored report, and a give-up.
        self._degraded = False
        # Whether an out-of-funds wall was hit *this wake* (issue #336). Once set, the rest of the
        # wake fails fast — no further model calls — rather than hammering an unfunded account; the
        # pending items are left for the next wake, which resumes them the moment a call succeeds.
        # Reset at the start of every wake (`wake`), so the first model call always attempts (the
        # self-heal probe).
        self._billing_blocked = False
        #: Has a turn this wake ended cut off at the model's output budget? (issue #490)
        #: While set, no further model work starts — see `_turn_truncated` for why. `_truncated`
        #: names the item whose turn it was, and `_pass` counts this wake's passes (issue #596).
        self._unfinished_turn = False
        self._truncated: tuple[str, str | None] | None = None
        self._pass = 1
        #: Per wake (issue #596): the items whose turns were cut off in this wake — a resume clears
        #: its count on progress only the first time this wake continues a turn — and the work the
        #: latch held back in the current pass.
        self._cut_off_this_wake: set[str] = set()
        self._held_back: list[tuple[str, str]] = []
        #: Items this wake saw left waiting, and why — reported at the end of the wake, and only
        #: for the ones still unsettled then, since a later pass may yet finish them (#596).
        self._deferred: dict[tuple[str, str], str] = {}
        #: Has this wake been admitted to model work by the breaker yet, and did the breaker hold it?
        #: (issue #592) A wake is counted once, at its first model work — see `_admit`.
        self._admitted = False
        self._breaker_held = False
        seat_charter(self.harness, onboard=onboard)

    @classmethod
    def from_env(cls, *, timeline: str | None = None) -> WakeAgent:
        """Build a fully wired wake agent from env vars — `TimelineAgent.from_env`'s twin.

        Reads the same provider/credential/charter vars, plus `HARNESS_HOME`, which
        wake mode requires: it is where the transcript and the high-water mark
        persist across the separate processes a router spawns. `timeline` overrides
        `BASECRADLE_TIMELINE` (the router passes it on the command line).

        Token reuse matters most here: each wake is a fresh process, so without
        persistence a credential-only agent would mint a new token (a new platform
        Session) on every wake. `_client_from_env` mints only when the token is missing
        or dead and writes it back to `BASECRADLE_ENV_FILE`, so the next wake — which
        sources that same file — reuses it. See `_token` for the full lifecycle.

        `BASECRADLE_HANDLING_DIR` (optional, set by the router) is where it recorded the handling
        instructions of the messages it delivered (see `_handling`, issue #1118); unset → no
        message has any.
        """
        home = os.environ.get("HARNESS_HOME")
        if not home:
            raise ValueError(
                "Wake mode requires HARNESS_HOME — the directory where the agent's "
                "transcript and high-water mark persist across wakes."
            )
        timeline = timeline or os.environ[TIMELINE_ENV]
        # Inside the wake's context, so every MCP server it starts is told the timeline (`wake_env`).
        with in_wake(timeline):
            provider, resolved, memory, bridge = _resolve_tools_and_provider()
        harness = wake_harness(
            provider,
            resolved,
            tools=resolved.tools,
            home=home,
            # The code-execution Asset bridge (when active) harvests a run's output files +
            # source into Assets after each code-exec turn, then feeds their uuids back. None
            # when code execution isn't opted in → the engine loop is unchanged.
            turn_hook=bridge.on_reply if bridge is not None else None,
            # The context budget (issue #276). A wake replays the *whole* persisted transcript, so
            # without this a standing agent grows monotonically into its model's context ceiling and
            # bricks. `HARNESS_MAX_CONTEXT_TOKENS` overrides the ceiling (0 disables compaction);
            # otherwise the adapter is asked and, failing that, a conservative floor is assumed.
            # Compaction is a transcript concern and is never joined to the memory provider
            # (issue #561): the summary lives in the transcript and is deleted with it.
            compactor=_compactor_from_env(provider),
        )
        return cls(
            harness,
            timeline=timeline,
            client=_client_from_env(),
            context_messages=_context_messages_from_env(),
            onboard=_onboard_from_env(),
            code_bridge=bridge,
            # `or None` so a set-but-blank value reads as *off*, not as the working directory.
            handling_dir=os.environ.get(HANDLING_DIR_ENV) or None,
            # The active tool manifest (built-ins + notes) for the persistent brief, so it
            # names exactly the tools this config resolved — never a present-but-broken one.
            tool_manifest=resolved.manifest,
            # The env-selected memory provider, whose observe/context hooks fire in the wake
            # loop. Default SQLite → no-op hooks → behavior unchanged for @jt.
            memory_provider=memory,
            # Safe-by-default opt-out notices from tool resolution (active MCP servers,
            # policy-refused drop-ins). Empty by default → no safety section in the brief.
            safety_notices=resolved.notices,
            # What each active MCP server says about itself, and its operator's note (issue
            # #553). Empty unless a server has either → no ``mcp`` part in the brief.
            mcp_about=resolved.mcp_about,
            # Broken-shipped-default defects from tool resolution (issue #160). Empty when
            # every shipped default loaded → no defect section in the brief.
            defect_notices=resolved.broken,
            # The env-tuned cross-wake circuit-breaker, persisted under HARNESS_HOME beside
            # the marks/seen/claims stores. Generous defaults; off only if explicitly capped
            # to 0. The router's cross-agent breaker is the complementary layer.
            breaker=WakeBreaker.from_env(home),
            # The env-tuned AI↔AI read-speed pacer (issue #224, reworked #226). On by default
            # with the real reading-rate/floor defaults; a human peer is never paced, so replies
            # to humans are instant exactly as before.
            pacer=ReadPacer.from_env(),
            # The Loop-2 mid-generation staleness rebuild cap (issue #226). Env-tuned; the Nth
            # build posts unconditionally. Shares the pacer's `HARNESS_PACE_ENABLED` kill switch.
            max_builds=_pace_max_builds_from_env(),
            # The per-wake MCP image store (issue #318), so the assets ``post_image`` action can
            # post a screenshot an MCP tool returned. ``None`` unless an MCP server's tools loaded.
            mcp_images=resolved.mcp_images,
            # The active MCP servers (issue #892), named on the `wake start` line: the journal's one
            # record, per wake, that this agent runs beyond the safe-by-default tool set.
            mcp_servers=resolved.mcp_servers,
        )

    def wake(
        self,
        *,
        trigger: str | None = None,
        event_trigger: str | None = None,
        asset_trigger: str | None = None,
    ) -> list[object]:
        """Reconcile this timeline once — unseen messages, posted assets, inbound webhook
        deliveries, *and* newly-activated tasks — and return every message that reached the
        timeline: the agent's own, through its tools, plus the harness's notices for a model that
        cannot be reached.

        A wake surfaces every kind of unseen actionable item on the timeline, not just
        new messages, because each kind arrives by a different route: a message and an
        asset are read from the timeline, a webhook delivery and a task activation are not
        items the timeline scan would surface on their own. Each kind has its own
        idempotency record so reconciling one never re-surfaces another, and all engage
        through the one session, so the agent perceives them in a single coherent
        conversation. Messages and assets pass through the **actor self-filter**, so the
        agent never reacts to its own posts. If nothing is unseen, no provider call is
        made and nothing is posted.

        **Engaging is not answering** (issue #293). The wake puts what it found in front of the
        model; the model decides what — if anything — to say, by calling the `messages` tool. A
        wake that returns `[]` may mean "nothing was unseen" *or* "the agent read it and chose
        silence", and the two are told apart by the journal, not by this return value: the second
        leaves an `unspoken` line carrying the reasoning.

        **The cross-wake circuit-breaker admits the first model work** (`_admit`), never the
        process: a wake that finds nothing to do is not counted, and one that finds work in a
        runaway burst (too many engaged wakes in the rolling window) **holds** for the cooldown,
        then does that work — it never drops it (issue #592). This is the backstop the in-wake
        `max_steps` cap and the actor self-filter don't cover: an *unknown* cross-wake loop.

        `trigger`, `event_trigger`, and `asset_trigger` are the optional uuids of the
        message, webhook event, or asset that fired the wake. **The router never passes
        them** — it wakes a harness agent with the timeline uuid alone — so each kind
        finds its own unseen items unaided: the newest on a first wake, everything past its
        mark thereafter. The triggers remain accepted for a manual or future-router
        invocation that does name an item (each only sharpens its own first-wake bootstrap
        and is ignored once that kind's record exists), but nothing depends on them. Task
        activations never used a trigger — the reconcile finds every activated-but-unhandled
        task, keeping the router thin.

        **Bookended in the log.** A wake is the harness's unit of work, so it opens with one
        INFO line naming what it is about to run with (timeline, trigger, provider, model, and
        the router's delivery id when it exported one) and closes with one naming what came of
        it (outcome, steps spent against the budget, messages posted, wall-clock). Between them
        sit the LLM, tool, and posted-message lines — so a wake reads end-to-end in the journal
        without the transcript. The end line rides a ``finally``: a wake that *crashes* is the
        one whose outcome matters most, and it still reports what it had done by then.

        **Every model call made inside it names this wake** (issue #782): its `llm end` line carries
        ``timeline`` and ``delivery`` (`in_wake`), whoever makes the call — the brain, a rerank, a
        describe — so a call that ended the wake can be joined to it on the board.
        """
        with in_wake(self.timeline_uuid):
            return self._wake(
                trigger=trigger, event_trigger=event_trigger, asset_trigger=asset_trigger
            )

    def _wake(
        self,
        *,
        trigger: str | None,
        event_trigger: str | None,
        asset_trigger: str | None,
    ) -> list[object]:
        """The body of `wake`, run inside its wake context."""
        started = time.monotonic()
        delivery = delivery_id()
        provider, model = describe_provider(self.harness.provider)
        _log.info(
            "%s %s",
            head("wake start", GREEN),
            kv(
                timeline=self.timeline_uuid,
                trigger=_trigger_label(trigger, event_trigger, asset_trigger),
                provider=provider,
                model=model,
                delivery=delivery,
                mcp_servers=",".join(self.mcp_servers) or None,
            ),
        )
        # `posted` is what the *harness* put on the timeline (its model-unreachable notices). What the
        # *agent* said is in `self.speech` — it speaks only through its tools now — so the two are
        # summed at the end rather than merged as they go, which is what keeps the bookend's count
        # honest without double-counting. Reset before any work, so a second wake in one process can
        # never report the first one's posts.
        posted: list[object] = []
        self.speech.reset()
        # Reset the in-memory out-of-funds latch (issue #336): the first model call of *this* wake
        # always attempts, so a wake after a human tops up the account self-heals. Only a billing
        # failure *this* wake re-arms it, short-circuiting the remaining calls.
        self._billing_blocked = False
        # Reset what this wake gave up on (issue #951): a second wake in one process starts clean.
        self.gave_up = None
        self._outage_items = {}
        self._tests = {}  # each wake reads its messages' handling afresh (issue #1118)
        # Reset the unfinished-turn latch (issue #490): a wake that leaves a turn cut off mid-answer
        # stops starting new model work, so the evidence that turn's resume depends on cannot be
        # compacted away by a later turn of this same wake. See `_turn_truncated`.
        self._unfinished_turn = False
        # Every wake is admitted to model work afresh (issue #592): a second wake in one process is
        # a second wake, and the breaker must count it.
        self._admitted = False
        self._breaker_held = False
        self._begin_memory_wake()
        outcome = "error"  # only a clean return past the reconciles earns another verdict
        stopped_by: str | None = None  # the signal that stopped the wake, when one did (#798)
        # The fault a deferred wake ended on, for its `wake end` line (issue #962): a deferred wake
        # writes no `wake failed`, so this is the one line that says what went wrong.
        ended_on: str | None = None
        # Every claims identity this wake takes — one per pass (#596) — so a stop can tell the claims
        # that are this wake's to settle from a rival's.
        self._wake_ids: set[str] = set()
        session: Session | None = None
        try:
            if self._held_by_notice():
                # Started by the harness's own outage notice, and by nothing newer (issue #957): the
                # work it says is waiting stays waiting, untouched, for the wake a peer starts.
                outcome = "ok"
                return []
            session = self.harness.session(self.source)
            # The claims this wake holds stay young while it makes progress (issue #532).
            session.heartbeat = self._progress
            self._brief = None  # compose the brief once this wake, lazily, before the model
            self._brief_composed = False
            self._brief_sections = {}
            self._pass = 1
            self._cut_off_this_wake = set()
            self._deferred = {}
            posted += self._reconcile(session, trigger, event_trigger, asset_trigger)
            # A turn cut off at the output budget latched the wake to keep its evidence safe (#490),
            # and nothing else stopped it — so finish it *now*, rather than on a next wake that no
            # event may ever start (issue #596). Each pass is exactly what the next wake would have
            # done (a fresh claims identity, so the unfinished turn is an orphan `_recover` resumes
            # through `_resume_orphan`), under #589's ceiling: the continuations of one wake all
            # count, so a turn that cannot finish stalls — visibly — within this wake, and a stall
            # settles it and clears the latch in its own pass, which then answers what came after.
            # `_MAX_WAKE_PASSES` is a backstop only; the ceiling ends each turn's run of passes.
            while self._truncation_latched() and self._pass < _MAX_WAKE_PASSES:
                self._pass += 1
                kind, item = self._truncated or (None, None)
                _log.info(
                    "%s %s",
                    head("wake continuing", GREEN),
                    kv(item=item, kind=kind, timeline=self.timeline_uuid, **{"pass": self._pass}),
                )
                posted += self._reconcile(session, trigger, event_trigger, asset_trigger)
            if self._truncation_latched():
                # Out of passes with the latch still set: name what is left waiting.
                if self._truncated is not None and self._truncated[1] is not None:
                    self._log_deferred(*self._truncated, reason="truncated")
                for kind, uuid in self._held_back:
                    self._deferred.setdefault((kind, uuid), "held_back")
            self._report_deferred()
            # A resume that failed on an outage was absorbed so the wake could answer the rest
            # (issue #951); if its item is still waiting, this wake gave up on that outage.
            absorbed = self._outage_left()
            if absorbed is not None:
                self._gave_up(absorbed, posted)
            # Everything this wake could decide, it has decided — so release the recovery evidence
            # a compaction is holding for items that are no longer in flight (issue #289). Last,
            # because it reads the claims the four reconciles have just settled.
            self._forget_settled(session)
            # What the brain's key has been billed, as its vendor states it, for the fleet's
            # reconciliation of logged cost against billed cost (issue #868). Last of the work, so
            # every call of the wake has settled, and inside the `try`, so a SIGTERM landing during
            # the read is a stop like any other (`except WakeStopped` below) rather than an escape
            # from the `finally` that would cost the wake its bookend. A wake that failed or was
            # stopped before this point writes none; the next wake's figure is cumulative. It
            # raises nothing but a stop.
            log_key_spend(provider, timeline=self.timeline_uuid, delivery=delivery)
            # A wake that gave up on an outage a resume absorbed exits `75` all the same, so while
            # another attempt follows it is deferred, exactly as the raised outage below is (#957).
            outcome = DEFERRED if self.gave_up is not None and another_attempt_follows() else "ok"
            return posted + self.speech.posts
        except TRANSIENT_FAILURES as exc:
            # A temporary provider fault outlasted every in-call retry and is ending the wake with
            # its work pending (issue #951). Recorded so the entrypoint exits `EX_TEMPFAIL`, and on
            # the router's last attempt the timeline is told once. Then it goes on out, exactly as
            # before: `wake failed`, the claim in flight, the next wake re-driving or resuming it.
            #
            # The notice is a platform post, so a stop can land inside it, and a raise inside this
            # handler is never caught by the `except WakeStopped` below: the stop is settled here,
            # or the next wake would resume a stopped turn as a crash (#798).
            try:
                self._gave_up(exc, posted)
            except WakeStopped as stop:
                outcome, stopped_by = "stopped", self._settle_stop(stop, session)
                raise
            # Not yet a failure while the router is about to try again (issue #957): the wake is
            # deferred, in the router's own word. The last attempt, and a wake no attempt follows,
            # keep `outcome=error`.
            if another_attempt_follows():
                outcome, ended_on = DEFERRED, _fault_text(exc)
            raise
        except WakeStopped as stop:
            outcome, stopped_by = "stopped", self._settle_stop(stop, session)
            raise
        except Exception as exc:
            # Every other fault ends the process with exit `1`, caught or not, and the router runs an
            # exit `1` again inside the same attempt while a quick try remains (issue #962,
            # basecradle-router#533). Until then it is not yet a failure, by #957's rule: deferred,
            # with the error on this wake's own `wake end` line. (A deleted timeline, the one fault
            # that exits `0`, is found at construction and never reaches here.)
            if another_try_follows():
                outcome, ended_on = DEFERRED, _fault_text(exc)
            raise
        finally:
            # This wake is over; its claims are no longer its to keep alive (issue #532). A session
            # reused after it must not go on refreshing what it left in flight.
            if session is not None:
                session.heartbeat = None
            # `max_steps` is a **per-turn** budget and a wake may take several turns — one per
            # activated task, posted asset, or webhook delivery (unseen messages batch into a
            # single turn), *plus* one for every mid-generation rebuild the staleness guard makes
            # (`_generate_settled`). So the turn count rides alongside the step total: without it
            # a legitimate 3-turn wake reading `steps=30/24` would look like a blown budget rather
            # than three turns of ten.
            engine = self.harness.engine
            _log.info(
                "%s %s",
                head("wake end", BLUE),
                kv(
                    timeline=self.timeline_uuid,
                    outcome=outcome,
                    signal=stopped_by,
                    error=ended_on,
                    turns=engine.turns_run,
                    steps=f"{engine.steps_used}/{engine.max_steps}",
                    # Everything that reached a timeline: the harness's own notices plus
                    # every message the agent *chose* to send through its tools. `posted=0` is now a
                    # real and legitimate outcome — the agent read, thought, and decided not to speak
                    # — so this count is what makes a silent wake **visibly** silent rather than
                    # indistinguishable from a broken one. Its reasoning is on the `unspoken` line.
                    posted=len(posted) + len(self.speech.posts),
                    duration=f"{time.monotonic() - started:.2f}s",
                    delivery=delivery,
                ),
            )

    def _reconcile(
        self,
        session: Session,
        trigger: str | None,
        event_trigger: str | None,
        asset_trigger: str | None,
    ) -> list[object]:
        """One pass over the four kinds — what a wake does, and what a repass does again (#596).

        Everything here is per *pass*. A repass is the next wake run early, so it starts the way a
        wake does: a fresh ledger, a fresh read cursor, no recovery verdicts, and — the one that
        makes it work — a **fresh claims identity**, so the turn the previous pass left unfinished
        is an orphan of "another wake of this process" (`_orphaned` rule 2) and is finished by the
        recovery path that already finishes a dead wake's turn, count and all. What is per *wake*
        is kept: the breaker's admission (one wake, counted once), the speech ledger (the bookend
        counts the whole wake) and the composed brief.
        """
        posted: list[object] = []
        # The per-wake bookkeeping, **per kind** (issues #285, #289). `_ledger[kind]` is every
        # item of that kind this wake looked at, in timeline order, with what it decided —
        # `_settle` reads it to move that kind's record, and may never move it past an item that
        # is not settled. Keyed by kind because the four records are independent: a message a
        # concurrent wake still holds must not pin the *asset* mark. `_cursor` is the message
        # path's in-wake read cursor (distinct from the persisted mark, which no longer advances
        # at claim time).
        self._ledger: dict[str, list[tuple[str, str]]] = {
            kind: [] for kind in (_MESSAGES, _ASSETS, _EVENTS, _TASKS)
        }
        self._cursor: str | None = None
        # What `_recover` decided about each orphaned message, before this wake called the
        # model at all (issue #297). `_readmit` reads it rather than recomputing: recovery
        # reasons from the transcript, and the transcript stops being pristine evidence the
        # moment this wake writes to it — which it does from inside `_absorb`'s own re-read
        # loops. An orphan with no entry here is one recovery declined; it stays `_PENDING`.
        self._recovered: dict[str, str] = {}
        # Turns this wake has already resumed, and how that went. A dead wake's turn carried a
        # *batch*, so several of its messages arrive here as orphans of the same turn — and a
        # turn is finished **once**. On the happy path the transcript says so by itself (the
        # resumed turn now has a narration, so the rest commit), but a resume that failed leaves
        # the turn looking exactly as unfinished as it did before, and without this the next
        # message of the same batch would resume it *again* — a second full step budget, and a
        # second post under the next ordinal, which no key dedupes.
        self._resumed: list[tuple[Message, str]] = []
        # The latch a truncated turn sets (issue #490), and which item's turn set it — per pass,
        # because a repass exists to clear it.
        self._unfinished_turn = False
        self._truncated: tuple[str, str | None] | None = None
        self._held_back = []
        # A hold the breaker served belongs to the pass whose message list predates it.
        self._breaker_held = False
        # A fresh identity per *pass*, not per process: an agent that wakes twice in one
        # process must see its own earlier wake's abandoned claims as orphaned, not as "mine".
        self.claims.wake = uuid4().hex
        self._wake_ids.add(self.claims.wake)
        posted += self._wake_messages(session, trigger)
        posted += self._wake_assets(session, asset_trigger)
        posted += self._wake_events(session, event_trigger)
        posted += self._wake_tasks(session)
        return posted

    def _stop_held(self, stop: WakeStopped) -> None:
        """Settle every item this wake holds in flight as **stopped** (issue #798).

        Read off the claims rather than kept in memory, because what this wake holds is exactly what
        the claims directory says it holds: an item an earlier pass left cut off (a fresh identity
        since, so not in `ClaimStore`'s own held set), or one a take-over this wake won and was
        stopped inside. Best-effort per item — a claim it cannot write stays in flight, and the turn's
        `STOPPED_NOTE` is what then tells the next wake (`_turn_stopped`). Never raises: this runs
        inside the grace window, and the stop must reach the entrypoint.
        """
        owners = frozenset(self._wake_ids)
        reason = f"stopped: the wake received SIG{stop.signal_name}"
        for kind in (_MESSAGES, _ASSETS, _EVENTS, _TASKS):
            # `Exception`, not `OSError`: a claim file that is not UTF-8 raises `UnicodeDecodeError`
            # from the read, and anything that escaped here would replace the stop on its way out.
            try:
                held = self.claims.unsettled(self.timeline_uuid, kind=kind)
            except Exception as error:  # noqa: BLE001 - nothing may replace the stop
                _log.warning("Could not read the %s claims to stop them: %s", kind, error)
                continue
            for uuid in held:
                try:
                    if not self.claims.stop(
                        self.timeline_uuid, uuid, kind=kind, owners=owners, reason=reason
                    ):
                        continue
                except Exception as error:  # noqa: BLE001 - nothing may replace the stop
                    _log.warning("Could not settle the %s %s as stopped: %s", kind, uuid, error)
                    continue
                self._log_stopped(uuid, kind, reason="signal", signal=stop.signal_name)

    def _note_stop(self, session: Session | None) -> None:
        """End the turn the stop interrupted on `STOPPED_NOTE`, wherever in it the stop landed (#798).

        The claim settled by `_stop_held` is the primary record, and the note is what backs it when
        that write fails: the next wake reads it (`_turn_stopped`) and settles the item rather than
        resuming or re-driving it. `_drive` writes the note when the stop lands inside the engine;
        this covers every other landing — before the model was called, inside a re-issue, a
        compaction, a describe. A turn that already ends on its narration finished (and its claim
        committed with it), and one that already ends on the note needs nothing. Never raises.
        """
        if session is None:
            return
        try:
            turn = session.current_turn
            if turn is None:
                return
            work = _turn_work(session.history, turn)
            if _turn_narration(work) is not None or _turn_stopped(work):
                return
            session.end_turn_stopped()
        except Exception as error:  # noqa: BLE001 - nothing may replace the stop
            _log.warning("Could not end the stopped turn on its stop note: %s", error)

    def _log_stopped(
        self, uuid: str, kind: str, *, reason: str, signal: str | None = None, handle=None
    ) -> None:
        """One `wake stopped` line per item a stop settled — never silent, never a page (#798)."""
        _log.warning(
            "%s %s",
            head("wake stopped", YELLOW),
            kv(
                item=uuid,
                kind=kind,
                timeline=self.timeline_uuid,
                handle=handle,
                signal=signal,
                reason=reason,
            ),
        )

    def _truncation_latched(self) -> bool:
        """Did this pass stop early only because a turn was cut off at the output budget? (#596)

        Out of funds is a different wall: another pass would hit it again, and the billing notice
        is what tells the human. Only the truncation latch is one a repass can clear — and it is
        read even when the truncated turn has since stalled (`_truncated` cleared), because the
        latch still held back whatever came after it in the pass, and the next pass answers that.
        """
        return self._unfinished_turn and not self._billing_blocked

    def _log_deferred(self, kind: str, item: str | None, *, reason: str) -> None:
        """Note that an item may be left waiting for a later wake that nothing is scheduled to start.

        Noted, not yet logged: a later pass of this wake may still settle it (a stall note refused
        on one pass and posted on the next, a resume that failed on an outage and was retried after
        another cut-off turn kept the wake going). `_report_deferred` decides at the end.
        """
        if item is not None:
            self._deferred[(kind, item)] = reason

    def _report_deferred(self) -> None:
        """Log `wake deferred` for every noted item still unsettled as the wake ends (issue #596).

        The capital's line: with finishing done in-wake, an item still waiting here is waiting on a
        wake no event may ever start — a resume that hit an outage, a stall note the platform
        refused, or (only past the pass backstop) a cut-off turn or the work its latch held back.
        Greppable, so the fleet can decide later whether it pages. An item a later pass settled is
        not reported: the line must never claim something is stuck that this wake finished.
        """
        for (kind, uuid), reason in self._deferred.items():
            claim = self.claims.read(self.timeline_uuid, uuid, kind=kind)
            if claim is not None and claim.settled:
                continue
            _log.warning(
                "%s %s",
                head("wake deferred", YELLOW),
                kv(item=uuid, kind=kind, timeline=self.timeline_uuid, reason=reason),
            )

    # --- the cross-wake circuit-breaker --------------------------------------

    def _admit(self) -> bool:
        """Admit this wake to model work on the breaker — once — and report whether this call held.

        Called at the head of every path about to reach a model: `_respond` (the message batch),
        `_act_on` (an asset, a webhook delivery, an activated task — before the item is rendered,
        because rendering a picture for a blind brain is itself a describer call), and
        `_resume_orphan` (before the take-over, so a kill mid-hold never reads as a failed resume
        against #589's ceiling). Only the first call of a wake does anything: the breaker counts
        *wakes*, so one that runs several turns is counted once.

        **Why here and not at process start** (issue #592). The breaker exists to stop a loop that
        burns model calls, and a wake that found nothing to do burned none. Counted at start, the
        router's replay of a long wake's backlog — ten empty wakes in 25 seconds — tripped it, and
        the wake that tripped it was carrying a founder's question.

        **A trip holds; it never drops.** Over the cap, the trip line is logged at once (it is what
        the fleet's *Circuit Breaker Tripped* alert reads), the wake waits out the cooldown with its
        items still claimed, then logs the reset and does its work — so the burst's last event,
        usually the live one, is answered by the wake that carried it, not by whichever wake a third
        party's next post happens to start. A trip found already standing (its holder was killed
        mid-hold) is finished the same way, with what is left of its cooldown.

        **Every line is a log line, never a timeline post** (issue #293). The breaker once also
        posted in the agent's voice ("I appear to be in a wake loop here…"), words the agent never
        wrote; under the Unspoken Channel the harness does not speak for the agent.

        Returns True when *this* call held, and `_breaker_held` records that the wake did, so the
        message path can fold in what landed meanwhile (`_absorb_after_hold`) whether the hold
        happened ahead of its batch (in a resume) or at it.
        """
        if self._admitted:
            return False
        self._admitted = True
        decision = self.breaker.admit(self.timeline_uuid)
        if decision.tripped:
            _log.warning(
                "%s",
                breaker_tripped_line(
                    timeline=self.timeline_uuid,
                    count=decision.count,
                    threshold=self.breaker.max_wakes,
                    window=self.breaker.window,
                    cooldown=self.breaker.cooldown,
                    hold=decision.hold,
                ),
            )
        elif decision.hold > 0:
            # A trip found standing (its holder was killed mid-hold) is served without a trip line
            # of its own, so the wait is announced here before it starts (issue #1061).
            _log.warning(
                "Holding %.1fs for the wake breaker before answering on timeline %s: a trip there "
                "is still standing, and this is the rest of its %gs cooldown.",
                decision.hold,
                self.timeline_uuid,
                self.breaker.cooldown,
            )
        self._breaker_hold(decision.hold)
        self._breaker_held = decision.hold > 0
        if decision.reset:
            self.breaker.release(self.timeline_uuid)
            _log.warning("%s", breaker_reset_line(timeline=self.timeline_uuid, held=decision.hold))
        return self._breaker_held

    def _breaker_hold(self, seconds: float) -> None:
        """Wait `seconds` for the breaker, keeping this wake's claims alive while it does.

        A holding wake has already claimed what it is about to answer, so it beats those claims
        (issue #532) at least every `_CLAIM_BEAT_EVERY`: a claim's age must mean the time since its
        owner last made progress, and a wake deliberately waiting is alive, not orphaned. The
        default hold fits inside one interval; an operator's cooldown need not.
        """
        remaining = seconds
        while remaining > 0:
            step = min(remaining, _CLAIM_BEAT_EVERY)
            self.breaker.wait(step)
            remaining -= step
            self.claims.beat()

    # --- messages ------------------------------------------------------------

    def _wake_messages(self, session: Session, trigger: str | None) -> list[object]:
        """Answer unseen messages: bootstrap on the first wake, else reply incrementally."""
        mark = self.marks.get(self.timeline_uuid)
        if mark is None:
            return self._bootstrap(session, trigger)
        unseen = _messages_since(self.client.messages.filter(timeline=self.timeline_uuid), mark)
        return self._respond(session, unseen)

    # --- posted assets -------------------------------------------------------

    def _wake_assets(self, session: Session, asset_trigger: str | None) -> list[object]:
        """Surface a peer's posted files (assets) and let the agent engage with them.

        An asset is a timeline item, like a message, so it rides the same high-water
        mark — but the wake's *message* scan reads only messages, so a file a peer
        shares would otherwise go unseen. This is the founder's minimum wake set: a
        peer posts an image or a doc, and the agent perceives it (and can `view`,
        `read`, or `listen` to it via the assets/audio tools). The router wakes with the
        timeline uuid alone, so on the first wake (no mark, no `asset_trigger`) the agent
        acts on the **newest** unseen asset — the one that almost certainly woke it —
        bounding a fresh agent to a single action rather than replaying every file posted
        before it arrived. A named `asset_trigger`, when a manual/future invocation passes
        one, acts on that asset and everything newer.

        The **actor self-filter** is load-bearing here: an asset the agent itself posted
        — most importantly an image it just generated with `generate_image` — is skipped
        (never acted on), while its mark still advances, so the agent cannot react to its
        own output and spiral into generating image after image. `_respond_assets`
        applies that filter through the shared `_act_on` loop, so it holds on the trigger
        path too (a wake somehow fired on the agent's own asset is still a no-op).
        """
        mark = self.marks.get(self.timeline_uuid, kind=_ASSETS)
        if mark is None:
            return self._bootstrap_stream(
                session,
                self.client.assets.filter(timeline=self.timeline_uuid),
                asset_trigger,
                _ASSETS,
                self.client.assets.get,
                self._respond_assets,
            )
        unseen = _assets_since(self.client.assets.filter(timeline=self.timeline_uuid), mark)
        return self._respond_assets(session, unseen)

    def _respond_assets(self, session: Session, assets: list[object]) -> list[object]:
        """Perceive each newly-posted asset, skipping the agent's own (the self-filter).

        `_perceive_asset` fetches the file and presents an image **inline** so the agent
        actually sees a peer's picture (not just a description of it); media it cannot yet
        fully perceive degrades to a description rather than erroring.
        """
        return self._act_on(
            session,
            assets,
            self._perceive_asset,
            _incoming_asset_text,
            kind=_ASSETS,
            skip=self._is_own,
        )

    def _perceive_asset(self, asset: object) -> tuple[str, list[ImageContent]]:
        """A peer's posted asset as the agent perceives it: an image shown, else described.

        The asset-wake's perception step, and the reason the seam is more than a
        notification: for a viewable image the bytes are fetched and handed to the model as
        input (via `image_input`, the same gate the `view` tool uses), so a vision-capable
        agent *sees* the shared picture on wake. Anything it cannot yet fully perceive —
        a non-image file, an unviewable/oversized image, or an image whose download fails —
        degrades to the text description (`_incoming_asset_text`), which names the file and
        its type and points at the tools, so the seam is graceful, never an error.

        **A posted video is acknowledged, never auto-watched** (issue #471). The assets tool's
        `watch` action exists
        and the hint names it, but loading a clip and decoding frames is a real cost, so it stays
        the *agent's* call the same way `read` and `listen` do — the wake says what arrived and
        the agent decides whether to look. Auto-watching would spend an agent's context on every
        clip anyone posts, which is the opposite of the on-demand discipline every other heavy
        perception path here follows.

        **A model with no vision input degrades the same way, but on purpose** (issue #228). A
        text-only model (e.g. ``z-ai/glm-5.2``) cannot take an image, so blind-sending one either
        has the endpoint 404 the wake or — worse, and what actually happened before this — the image
        is silently dropped on the wire and the model reads a *"Looking at it now"* caption for a
        picture it never received. So the vision gate runs first: no vision → never an image and
        never the misleading caption. The gate fails open (`model_sees_images`), so a vision-capable
        agent, or one whose capability can't be read, is unaffected.

        **What "degrades" means then depends on whether a describer is configured** (issue #472):
        with one, the picture is *described on arrival* by a second, vision-capable model, so a
        blind agent gets the content rather than only an honest note; without one — the shipped
        default — it is exactly the #228 behavior, the clean `_incoming_asset_text` description and
        a **loud** degrade log line. Either way this is `_describe_on_arrival`'s call, so the
        asset-wake and the engine's `view` path degrade identically.
        """
        file = asset.content.file
        if _is_image(file.content_type):
            if not model_sees_images(self.harness.provider):
                return self._describe_on_arrival(asset, file), []
            try:
                shown = image_input(file)
            except httpx.HTTPError:
                shown = None  # fetch failed: degrade to a description, never an error
            if isinstance(shown, ImageContent):
                intro = (
                    f"[{asset.created_at}] {asset.user.handle} posted a file to this "
                    f"timeline: {_describe(asset)}."
                )
                return f"{intro} Looking at it now.", [shown]
        # Non-image, unviewable/oversized image, or a failed fetch: describe, don't show.
        return _incoming_asset_text(asset, self._asset_actions()), []

    def _describe_on_arrival(self, asset: object, file: object) -> str:
        """A posted image, for a model with no vision: described by a describer, or said plainly.

        With a describer configured (issue #472) the picture is *described on arrival*, the same
        way a sighted model is *shown* it on arrival — so the two perception paths, `view` and the
        asset wake, degrade identically. Without one (the shipped default) this is byte-for-byte
        the #228 behavior: the clean `_incoming_asset_text` description and the loud degrade line.

        Two details of the described line are the same decisions the engine's path makes, spelled
        here because a reader will otherwise take them for accidents:

        - It is wrapped in the **shared** `described_caption`, so the description **names the
          describer** on this path exactly as it does on `view` and `watch`. Without that the
          agent reads a paragraph about a picture it never received as its own perception — and so
          does anyone reading its memory a month later. One spelling, one place, three paths.
        - The `_ASSET_TOOL_HINT` is deliberately **not** appended. That pointer's whole job is
          *"here is how to open this file"*, and the file has just been opened for the agent; a
          blind agent cannot `view` it anyway. It is harness framing either way (issue #438), so
          nothing that gets mined changes — the mined half stays `_asset_dialogue` on both branches.

        The describer's own failures are its business (it logs them and answers ``None``); every
        outcome here still returns a real line for the model to read, so a wake never dies over a
        picture.
        """
        describer = self.harness.engine.describer()
        described = None if describer is None else self._described_image(describer, file)
        if described is not None:
            caption = described_caption(asset.content.file.filename, describer.model, described)
            return f"{_asset_dialogue(asset)}\n{caption}"
        self._log_image_degrade(asset)
        # No vision, no describer: the description, said plainly.
        return _incoming_asset_text(asset, self._asset_actions())

    def _asset_actions(self) -> Sequence[str]:
        """Which senses this agent's assets tool actually offers (issue #484).

        Read off the **bound tool**, never re-derived from the environment: the tool is what
        answers the model, so anything that tells the model what it can do has to be reading the
        same object. An agent with no assets tool at all (a pruned overlay) falls back to the full
        set, which costs nothing — there is no asset hint to render without an assets tool.
        """
        registry = self.harness.tools
        if "assets" not in registry:
            return ALL_ASSET_ACTIONS
        return getattr(registry.get("assets"), "actions", ALL_ASSET_ACTIONS)

    def _described_image(self, describer: object, file: object) -> str | None:
        """The describer's words for a posted image, or ``None`` if it could not answer.

        The describer is the **engine's** (`Engine.describer`), memoized there — so an agent whose
        wake perceives an asset *and* calls `view` builds one adapter instance, not two, and the
        two paths can never end up describing with different models. It is also one *describe*,
        not two (issue #664): the describer remembers its answer for the wake, keyed by the bytes
        it was shown, and `view` fetches through the same `image_input` and so hands it the same
        bytes.

        The fetch is `image_input`, the same viewability gate the engine's `view` path uses: an
        oversized or unviewable file gets the plain description, exactly as before, rather than a
        describer call that would only fail.
        """
        try:
            shown = image_input(file)
        except httpx.HTTPError:
            return None  # the fetch failed: degrade to the description, never an error
        if not isinstance(shown, ImageContent):
            return None  # unviewable or oversized: the plain description says why
        return describer.describe_images([shown])

    def _log_image_degrade(self, asset: object) -> None:
        """The loud, greppable record that a posted image was swapped for its text description (#228).

        A silent degrade is a defect (issue #293's visibility law) — an agent that can't see an image
        should say so on the record, so this is a WARNING (it stands out under a severity filter in
        the box's Live Tail) naming *which* asset and *which* model. The agent identifier is **not**
        hand-prefixed here: the router's wake-runner stamps it into journald
        (``SYSLOG_IDENTIFIER=basecradle-wake-<agent>``) and the shipping layer renders it, so every
        line already carries ``[<agent>]`` in the tail — duplicating it in the message is exactly what
        `_observability` forbids. This line's job is the *what*.
        """
        _, model = describe_provider(self.harness.provider)
        _log.warning(
            "image degraded to text %s",
            kv(
                timeline=self.timeline_uuid,
                asset=asset.content.uuid,
                filename=asset.content.file.filename,
                model=model,
                reason="no_vision_input",
            ),
        )

    # --- webhook events ------------------------------------------------------

    def _wake_events(self, session: Session, event_trigger: str | None) -> list[object]:
        """Surface unseen inbound webhook deliveries and let the agent act on them.

        A received webhook event is *not* a timeline item the way a message or an
        activated task is — so a woken agent never sees one unless it goes looking.
        This is that lookup: the same idempotent high-water-mark discipline used for
        messages, over the SDK's webhook-events read surface. The router wakes with the
        timeline uuid alone, so on the first wake (no mark, no `event_trigger`) the agent
        acts on the **newest** unseen delivery — the one that almost certainly woke it.
        This is the fix for the live bug where a `webhook_event.received` wake surfaced
        nothing: the old first-wake baselined silently when no trigger was passed, and the
        router never passes one, so every first delivery was dropped. A named
        `event_trigger`, when a manual/future invocation passes one, acts on that delivery
        and everything newer.
        """
        mark = self.marks.get(self.timeline_uuid, kind=_EVENTS)
        if mark is None:
            return self._bootstrap_stream(
                session,
                self.client.webhook_events.filter(timeline=self.timeline_uuid),
                event_trigger,
                _EVENTS,
                self.client.webhook_events.get,
                self._respond_events,
            )
        unseen = _events_since(self.client.webhook_events.filter(timeline=self.timeline_uuid), mark)
        return self._respond_events(session, unseen)

    # --- the first wake for a creation-ordered stream (events, assets) --------

    def _bootstrap_stream(self, session, items_filter, trigger, kind, fetch_one, respond):
        """First wake for a creation-ordered, mark-tracked stream (webhook events, assets).

        There is no persisted mark yet. **The router wakes a harness agent with the
        timeline uuid alone — it never names the triggering item** (see basecradle-router
        `wake_command`), so in production `trigger` is always `None`. A no-trigger first
        wake therefore acts on the **newest** unseen item — the one that almost certainly
        woke us — exactly as the message bootstrap replies to the newest message on a fresh
        join; `respond` advances the mark to it (and applies the asset self-filter, so the
        agent's own newest post is marked-but-not-acted, never a wake-loop). Older items
        are left behind, not replayed, so a fresh agent is bounded to a single action
        rather than flooded by a backlog it was never woken for. Acting on the newest is
        what makes a webhook delivery (and a peer's posted asset) actually surface under
        the real router contract; baselining silently was the live bug where the first
        delivery of each kind was dropped.

        With a trigger (a manual or future-router invocation that does name the item), act
        on that item and everything newer, then baseline to the true newest so the next
        wake is incremental. `fetch_one` retrieves the trigger by uuid if a burst pushed it
        past the fetched window, so a named item is never silently dropped.

        **The reply set is widened back over anything a dead wake never settled** (issue #289) —
        `_extend_over_unfinished`, the same guard the message bootstrap has carried since #285, and
        it is needed here for the same reason and *only* since #289. The mark now advances at
        settle rather than at claim, so a wake that dies mid-turn on the very first asset of a
        timeline leaves **no mark at all** — and this path then runs again, sees no mark, and
        bootstraps. Acting on `recent[0]` alone would step straight over that orphan if anything
        newer had landed in the meantime, and the baseline would then bury it forever: the drop
        this issue exists to remove, sneaking back in through the one path that *jumps* the mark
        instead of stepping it.

        **Known bound — newest-only acts on one item on a *cold* first wake.** This is the
        first reconcile of this kind *ever* (no mark yet, and nothing left unsettled), so "newest
        only" is intentional: it bounds a fresh agent to a single action instead of replaying a
        backlog. Two edges fall out of it, both strictly better than the old baseline-silently
        behavior (which acted on nothing) and both confined to the cold first wake — every wake
        after the mark exists acts on **all** unseen items past it:
        - *Cold-start burst:* if several items of this kind predate the very first wake,
          only the newest is acted on and the rest are marked seen. In the live router flow
          each new item triggers its own wake, so this only bites items delivered before the
          agent ever reconciled this kind.
        - *Self-authored newest:* if the newest item is the agent's own (a just-generated
          asset), the self-filter makes the wake a no-op and the mark still advances past an
          older unseen peer item. Acceptable for the same reason — in the per-event flow the
          peer item had its own earlier wake.
        If a future need makes dropping a cold-start burst unacceptable (e.g. webhook
        deliveries that must each be processed), act on all of `recent` here for that kind
        rather than `recent[0]`, accepting the join-time replay that trades against.
        """
        recent = _recent(items_filter, self.context_messages)
        stranded = self._stranded(recent, kind, fetch_one)
        if trigger is None:
            if not recent:
                # The stream is empty *now*, but a dead wake may still have claimed something that
                # has since aged out of it — that is work, and it is still owed.
                return respond(session, stranded) if stranded else []
            # Act on the newest unseen item — plus anything a dead wake left unsettled behind it;
            # `respond` settles them and advances the mark. See the notes above.
            split = self._extend_over_unfinished(recent, 0, kind)
            return respond(session, stranded + list(reversed(recent[: split + 1])))
        to_act = self._from_trigger(recent, trigger, fetch_one, kind)
        if not (to_act or stranded):
            return []  # no such item and an empty stream: nothing to do, nothing to mark
        posted = respond(session, stranded + to_act)
        # **The baseline may not sail past an undecided item** (issues #285, #289). `respond` has
        # just held the mark back from anything still in flight — an item a live concurrent wake
        # holds, one this wake declined to start — and jumping the mark to the true newest here
        # would step straight over it, hiding it from every future wake if its owner then died.
        # The bootstrap's baseline is a *jump*, not a step, so it is the one place the guard has to
        # be restated.
        #
        # Declining is safe rather than a stall. An item held by a *claim* resolves itself: its
        # owner either settles it (the next bootstrap reads a settled claim and the mark advances)
        # or dies (the next bootstrap finds it orphaned and recovers it). An item this wake declined
        # to start (out of funds, or behind a turn left cut off) is unclaimed, and the next pass or
        # wake takes it.
        if any(disposition == _PENDING for _, disposition in self._ledger[kind]):
            return posted
        newest = recent[0].content.uuid if recent else to_act[-1].content.uuid
        self.marks.set(self.timeline_uuid, newest, kind=kind)
        return posted

    def _stranded(self, recent: list[object], kind: str, fetch_one) -> list[object]:
        """Items a dead wake left unsettled that the bootstrap's **window cannot see** (issue #289).

        `_extend_over_unfinished` widens the act-set back over an orphan *inside* the window, and
        that is all it can do — the window is bounded (`context_messages`, 50 items). A burst can
        push an orphan clean out of it: a wake claims a webhook delivery and dies, sixty more land
        before the next wake, and the orphan is now the 61st-newest. The bootstrap would act on the
        newest, baseline the mark past everything, and a cursor never looks back — the delivery is
        gone, silently and permanently, which is the exact bug this issue exists to remove, arriving
        through the one path that *jumps* the cursor instead of stepping it.

        So the unfinished work is read from the **claims**, which know what the window does not, and
        each one the window missed is fetched by uuid. They are acted on **first** (they are older
        than everything in the window, by construction — a claim exists because a previous wake saw
        them), and the ledger therefore holds them in timeline order, which is what `_settle`'s
        cursor requires.

        This costs one directory read on a bootstrap, and a bootstrap only happens when this kind has
        never settled an item on this timeline — so there is nothing much there to read. An item that
        has since been deleted, or is unreadable, is skipped: the platform is the source of truth
        about what still exists, and a claim on a vanished item is not work anyone can do.
        """
        known = {_uuid_of(item) for item in recent}
        found = []
        for uuid in sorted(self.claims.unsettled(self.timeline_uuid, kind=kind)):
            if uuid in known:
                continue  # inside the window: `_extend_over_unfinished` has it covered
            try:
                found.append(fetch_one(uuid))
            except BaseCradleError:
                _log.warning(
                    "An unsettled %s (%s) is no longer readable on the platform; skipping it.",
                    kind,
                    uuid,
                )
        return found

    def _from_trigger(
        self, recent: list[object], trigger: str, fetch_one, kind: str
    ) -> list[object]:
        """The items to act on for a named trigger, oldest-first.

        Normally the trigger is in the fetched window: act on it and everything newer — widened
        back over anything a dead wake left unsettled, so a named trigger cannot bury an orphan the
        baseline below would then jump past (issue #289). If a burst pushed the trigger *past* the
        window (more than `context_messages` newer items arrived before the wake fired), the
        windowed scan would miss it — so fetch the named item directly and act on it together with
        the window, rather than silently dropping the one item the router explicitly woke us for.
        """
        for i, item in enumerate(recent):
            if item.content.uuid == trigger:
                split = self._extend_over_unfinished(recent, i, kind)
                return list(reversed(recent[: split + 1]))  # trigger and newer, chronological
        # Trigger not in the window: fetch it directly so it is never dropped, and act on
        # it before the window (it is older than everything fetched).
        try:
            triggered = fetch_one(trigger)
        except BaseCradleError:
            triggered = None  # gone or unreadable — act on what we can still see
        window = list(reversed(recent))  # all newer than the trigger, chronological
        return [triggered, *window] if triggered is not None else window

    def _respond_events(self, session: Session, events: list[object]) -> list[object]:
        """Act on each webhook delivery in order, advancing the event mark per delivery."""
        return self._act_on(
            session,
            events,
            _incoming_event_text,
            _incoming_event_text,
            kind=_EVENTS,
        )

    # --- activated tasks -----------------------------------------------------

    def _wake_tasks(self, session: Session) -> list[object]:
        """Carry out every activated-but-unhandled task on the timeline.

        A task activation is not a timeline item the wake's message scan would surface,
        so — like a webhook delivery — the agent must go looking. Unlike messages and
        events, an activated task is not a creation-ordered stream a high-water mark can
        track (a task scheduled earlier can activate later) and carries no terminal
        status the agent could set, so idempotency is a persisted *seen-set* (see
        `SeenStore`), backed by an atomic per-task claim (`ClaimStore`) for safety across
        concurrent wakes: act on each activated task whose uuid is not yet recorded.

        **What replaces "the un-advanced mark is the queue" here** (issue #289). The message
        path's recovery is cheap because the mark is a cursor: refuse to advance it and the
        unanswered message is still in the next wake's scan, by construction. A seen-set has no
        cursor to hold back — but it does not need one, because the **platform** is the queue: an
        activated task the agent never finished is still `status=activated`, so the scan below
        re-lists it on every wake until this agent records it. Withholding the seen-set entry is
        therefore exactly as strong as withholding the mark, and for a better reason — the queue is
        the platform's own state, not a cursor we maintain. So the record moves in one place
        (`_settle`), only over tasks whose fate is decided, and a wake that dies mid-turn leaves its
        task activated-and-unrecorded for the next wake to recover.

        **The claim, not the seen-set, is what stops the re-fire.** The task used to be *recorded*
        before it was acted on, to stop the live monkey pile-up: the task stayed `activated`, an
        action that re-woke the agent (a generated image posts an `asset.created`) re-surfaced it,
        and an act-then-record order let it fire again and again. Claim-first still holds — the
        claim lands before the turn — and the claim is the authoritative guard: a re-entrant wake
        loses the exclusive create and skips the task, exactly as it did when the seen-set had
        already been written. What the record-first order bought on *top* of that was nothing but
        the silent drop this issue removes. An activated-but-unhandled task is genuinely undone
        work — not stale history — so acting on all of them is correct, and needs no router-passed
        trigger, which keeps the router thin.

        The full activated list is drained (no `context_messages` window): a task is
        acted on one at a time, never seeded as history, so there is no token-cost
        argument for a cap — and a cap would silently drop tasks beyond it, since a
        newly-due task can sit anywhere in the (creation-ordered) list and no high-water
        mark guarantees a re-scan. The per-wake cost is the count of activated tasks on
        the timeline, the same order as the seen-set read this already does.
        """
        activated = list(self.client.tasks.filter(timeline=self.timeline_uuid, status="activated"))
        if not activated:
            return []
        seen = self.seen.all(self.timeline_uuid, kind=_TASKS)
        # Oldest-first, so the agent works the backlog in the order it was scheduled.
        unhandled = [task for task in reversed(activated) if task.content.uuid not in seen]
        return self._act_on(
            session,
            unhandled,
            _activated_task_text,
            _activated_task_text,
            kind=_TASKS,
        )

    # --- the shared act-on loop ----------------------------------------------

    def _act_on(
        self,
        session: Session,
        items,
        render,
        text,
        kind: str,
        skip=None,
    ) -> list[object]:
        """Engage the model on each item in order, recording it as handled **once it is settled**.

        The loop behind the three non-message reconcilers — posted assets, webhook deliveries,
        activated tasks. `kind` selects both the item's atomic claim namespace and the record
        `_settle` will advance (a mark for the two streams, the seen-set for tasks); the two used to
        be separate arguments that a comment warned must agree, and they are one now, so they cannot
        disagree.

        **Two renderers, because recovery and perception want different things.** `render` is what
        the *model* is shown — text, or a `(text, images)` pair when the item carries pictures to
        look at, which for an asset means **downloading the file**. `text` is the item as plain
        prose, and it is what the *recovery* uses: a resume needs the caption, never the pixels (the
        model already saw them, and the session evicted them after that turn), and the classifier's
        legacy fallback needs only something to compare against a turn's stored content. Handing
        recovery the perception renderer would re-fetch a peer's file to answer a question about the
        transcript.

        **It posts nothing** (issue #293). The turn's final text is the agent's *unspoken*
        narration: journaled, never posted. If the agent wants to say something about the file
        it was shown or the task that came due, it says it the one way anything is ever said
        here — by calling the `messages` tool, during the turn. So an activated task that ran
        quietly and told nobody is a *normal* outcome, not a lost reply.

        **Nothing is recorded until `_settle`, and that is the whole of issue #289.** This loop
        used to `record(item)` — advance the mark, add to the seen-set — *before* engaging the
        model, so any hard failure in between (the provider is down, the box is killed) left the
        item marked seen, never acted on, and **never looked at again by any future wake**. A
        posted asset, an inbound webhook delivery, and an activated task each carried that silent
        permanent drop, in exactly the shape #285 had already removed from the message path.
        They are now on the one mechanism: **claim before acting, record only what is settled,
        and recover what a dead wake left behind.** The claim still lands first and still decides
        the race, so a concurrent (or re-entrant) wake still loses it and skips — nothing about
        the exactly-once guard weakens. What changes is that a *crashed* wake's item is now
        recoverable instead of gone.

        **Recovery runs first, once, before this kind's first model call** — but that ordering is a
        *narrowing*, not the guarantee, and it is worth being exact about which is which. The
        transcript is the evidence, and this wake is a writer: an earlier kind's turn can compact it,
        and a resume inside recovery itself can compact it. There is no ordering that makes the
        evidence immutable, because **recovery is itself a writer**. What actually makes a destroyed
        turn safe is that a compaction *says* what it destroyed (`_context._carried_items`), so a
        missing turn is a **loud abandon** rather than a re-drive of a turn that may already have
        spoken (`_evidence_lost`). Running the pass up front is what keeps that rare; the summary's
        uuids are what keep it *correct*.

        **No item is answered without the model** (issue #955): every item here is either the agent's
        own or claimed and engaged, and nothing in an item's words changes that.

        **Never crash the wake (B2).** Both platform-touching steps degrade instead of
        raising: a refused post (`self._post` — the provider-failure report) is logged and the loop
        carries on; an engine that hits its step cap (`self._engage`) becomes a short unspoken note. So
        a wake that hits a locked timeline or the step cap exits 0 — no unhandled exception
        reaches the entrypoint, and the item still settles (no reprocess). A locked timeline
        now surfaces to the *model*, as the refusal its `messages` tool call returns, which is
        strictly better: the agent learns it cannot speak here and can act on that.

        `skip(item)` is the **actor self-filter** — the safety property. When it returns
        true (the item is the agent's *own* authored post — a message it sent, an image it
        generated), the item is *not* acted on, and its fate is final at once (no claim needed —
        there is nothing to make exclusive), so the agent never reacts to its own output and never
        wake-loops on it, while the skipped item is still recorded so it is not re-scanned forever.
        """
        posted: list[object] = []
        ledger = self._ledger[kind]
        self._recover(session, items, kind=kind, text=text)
        for item in items:
            uuid = item.content.uuid
            if skip is not None and skip(item):
                ledger.append((uuid, _FINAL))  # own post: never acted on, but never re-scanned
                continue
            if self._recovered.get(uuid) == _FINAL:
                # `_recover` settled this item already (committed a finished turn, or stalled one),
                # so no latch holds it back and the record may pass it.
                ledger.append((uuid, _FINAL))
                continue
            if self._billing_blocked or self._unfinished_turn:
                # Two reasons not to start another turn, and the ledger entry is the same for both:
                # leave the item **pending** so the record does not pass it and the next wake takes
                # it. *Out of funds* (issue #336) — every model call now fails the same way, so fail
                # fast rather than hammering an unfunded account. *An unfinished turn* (issue #490)
                # — a turn this wake left cut off is waiting on a resume, and its evidence is the
                # transcript; every further turn this wake runs can compact that evidence away
                # (`Session.send` ends in `_compact_if_needed`, and an over-length rescue compacts
                # hard), after which the next wake reads "no turn" and **abandons the item** rather
                # than finishing it. Stopping is what keeps `_recover`'s answer available. The items
                # left here are deferred, never dropped: unclaimed, unrecorded, and re-read by the
                # next pass (issue #596) — the same outcome `_generate_settled` already gives a
                # message that lands during its final build.
                ledger.append((uuid, _PENDING))
                if self._unfinished_turn:
                    self._held_back.append((kind, uuid))
                continue
            if self.claims.claim(self.timeline_uuid, uuid, kind=kind):
                disposition = _OURS
            else:
                # Already claimed: a live concurrent wake owns it, its fate is already settled, or
                # the wake that took it **died** — in which case `_recover` above has already
                # decided what to do about that, and this reads the verdict it reached.
                disposition = self._readmit(item, kind=kind)
            if disposition != _OURS:
                ledger.append((uuid, disposition))
                continue
            # The breaker counts this wake here, at its first model work — before `render`, which
            # for a blind brain is itself a describer call (issue #592).
            self._admit()
            # `render` returns the text the model reads, or a (text, images) pair when the
            # item carries pictures to *show* the model (the asset-perception path). Images
            # ride into the model's input on this turn and are evicted after (see `Session`).
            rendered = render(item)
            shown, images = rendered if isinstance(rendered, tuple) else (rendered, [])
            try:
                narration = self._engage(
                    session, shown, images, item, addressing=_addressing(item, kind, shown)
                )
            except _REPORTED_FAILURES as exc:
                # A permanent or out-of-funds provider failure: report it to the timeline once, model-
                # free, rather than propagating to a router-retry loop (issue #336). Permanent →
                # commit the item (the report handled it, never re-drive). Billing → leave the claim
                # in-flight (`_PENDING`) so it resumes after funding, and `self._billing_blocked` is now
                # set, so the gate above short-circuits the rest of this wake's items.
                disposition = self._report_provider_failure(
                    exc,
                    kind=kind,
                    item_desc=self._report_item_desc(item, kind),
                    log_item=uuid,
                    posted=posted,
                )
                if disposition == _FINAL:
                    self.claims.commit(self.timeline_uuid, uuid, kind=kind)
                ledger.append((uuid, disposition))
                continue
            self._unspoken(narration)
            truncated_turn = self._turn_truncated(kind=kind, item=uuid)
            # **Memory observes every engaged turn — posted or silent** (issue #293). It used to
            # fire only when a reply posted, which under silence-default would quietly drop facts
            # arriving in items the agent chose not to answer: a peer's birthday mentioned in a
            # message the agent had no reason to reply to must still be recallable, from any
            # timeline, later. The exchange is real whether or not anyone else heard it.
            self._observe(
                _dialogue_of(item, kind),
                narration,
                item=uuid,
                task_instructions=_instructions_of(item, kind),
                kind=kind,
                cut_off=truncated_turn,
            )
            if truncated_turn:
                # The turn is unfinished, so it is **not committed** (issue #490): the claim stays
                # in-flight, the record stops here, and the next wake finishes the turn. It *is*
                # handed to memory, above, and says it was cut off — a fragment is still the model's
                # own words, and the peer's half is real whatever happened on our side
                # (`_observe`'s `_STUCK_NOTE` precedent). What a provider does with it is its own:
                # the previous MemPalace adapter files it, and the resume's continuation beside it;
                # the `mempalace` adapter holds it until the resume completes it, and files it as it
                # stands once `_resume_window` says no resume can come (issue #1011). Withholding it
                # here would bet the peer's words on a resume that has three documented ways never
                # to happen (`_drop` twice, `_abandon` once).
                ledger.append((uuid, _PENDING))
                continue
            # **The claim settles the instant its turn ends — not at `_settle`, and this is not
            # tidiness.** `_act_on` runs one turn *per item*, and a later item's turn can compact the
            # transcript (`Session.send` ends in `_compact_if_needed`, and an over-length rescue
            # compacts hard). A compaction is destructive: it can summarize away *this* item's
            # finished turn. If the claim were still `in-flight` when that happened, the next wake
            # would find an orphan whose turn is gone, read that emptiness as "the model never saw
            # it", and **re-drive a turn that already spoke** — re-firing its tools. Committing here
            # means an item whose turn ended is never re-classified by anybody, whatever the items
            # behind it do to the transcript. A dead wake therefore leaves exactly **one** in-flight
            # claim per kind: the item it died on.
            self.claims.commit(self.timeline_uuid, uuid, kind=kind)
            ledger.append((uuid, _FINAL))
        self._settle(kind)
        return posted

    def _engage(
        self,
        session: Session,
        text: str,
        images: list[ImageContent],
        item: object | None = None,
        *,
        addressing: str | None = None,
    ) -> str:
        """Run the model on one item, degrading the engine's step-cap to a graceful note.

        Returns the turn's **unspoken narration** — the model's final text, which the caller
        journals and never posts (issue #293). Anything the agent wanted the timeline to see, it
        already sent itself, with the `messages` tool, during the turn.

        The think→act loop bounds runaway tool use with `max_steps` (`_engine`), raising
        `EngineError` when the model never settles. A wake must not crash on that — so it
        degrades to a short, honest note (unspoken — for the record, not for the peer) and the
        batch carries on.
        Other failures still propagate (the entrypoint reports them cleanly); this catches only
        the step-cap, the one the issue names.

        The no-reply informer is armed here, on the text the model is about to read: this is the
        one place that knows *what* the agent is being shown, and it is re-armed per model call
        because "was this addressed to me, and did I act?" is a question about a turn, not a wake.
        This path serves the non-message kinds (an asset, a webhook delivery, an activated task),
        so it never passes `counterpart_message`, and for a task that is a rule rather than a
        convenience. The one-on-one arm infers "a bare message on a 1-on-1 is for the other viewer",
        and the inference holds only because a message is never for its own author (the agent's own
        posts are self-filtered). **A task can be addressed to its own author** (issue #674: a task
        is a message with a send time, and a follow-up you schedule for yourself names you), so on a
        1-on-1 a bare task is as likely for its author as for the other viewer, the inference does
        not hold, and the arm must not fire. (The heartbeat of issue #332 was the symptom that
        exposed it, not the reason.) The mention arm still fires when the item addresses the agent
        by `@handle`, read from `addressing` (`_addressing`: a task's instructions, never the header
        that names its author) or, absent that, from `text`.

        The persistent brief rides *with* this call — spliced in just ahead of the user turn,
        so it is present and recent for the item it governs, and never persisted (see
        `_wake_brief`). The item's text is the retrieval query the memory provider's `context`
        hook ranks against, so recalled memory is relevant to this turn.

        `item` is the platform item this turn is answering — an asset, a webhook delivery, an
        activated task. It anchors the turn's idempotency keys and is recorded on the turn, exactly
        as a message batch's uuids are (issue #297). Both are what makes a wake killed *here*
        recoverable: the uuid says which item the model was shown, and the anchor is what any create
        in the turn keys against — identically on the wake that dies and the wake that finishes it.
        The keys were minted for these kinds before their recovery existed, on the bet that the day
        it landed they would already be right. It landed in issue #289, and they were.
        """
        self.informer.arm(text if addressing is None else addressing)
        self._degraded = False
        uuid = _uuid_of(item) if item is not None else None
        if uuid is not None:
            self.keys.begin(session, timeline=self.timeline_uuid, anchor=uuid)
        else:
            # No item to anchor on → **disarm**. Leaving the minter armed would key this turn's
            # creates to the *previous* turn's anchor while counting their ordinals off this turn's
            # work — reproducing a key the previous turn already used, so the platform hands back
            # the old record and the new message is never posted, silently, with the tool reporting
            # success. Unkeyed is the honest fallback: the create behaves as it always did.
            self.keys.clear()
        try:
            # Two steps, not one expression: `_brief_sections` is filled *by* composing the brief,
            # so reading it as a sibling keyword argument would make this correct only because
            # Python evaluates them left to right. Named first, it is correct for a reason a
            # reader can see.
            brief = self._wake_brief(query=text)
            narration = session.send(
                text,
                images=images,
                brief=brief,
                brief_sections=self._brief_sections,
                items=[uuid] if uuid is not None else None,
            )
        except EngineError as error:
            narration = self._stuck_note(error)
        # A call got through (a step-cap degrade still proves the provider answered) — clear any
        # billing-blocked marker (issue #336). A provider *failure* propagates instead and never
        # reaches this line, so the marker survives an outage.
        self._model_ok()
        return narration

    def _unspoken(self, text: str) -> None:
        """Journal a turn's final text — the Unspoken Channel's one delivery point (issue #293).

        This is where the auto-post used to be, and the swap is the whole design: what was
        broadcast to every viewer of a timeline is now written to the agent's own log and its
        memory. Nothing here reaches a peer, and **nothing is watching it** — it is a flight
        recorder. The agent's *speech* left earlier, through a tool, because it decided to speak.

        The three endings a turn can have are labelled, because they read nothing alike to whoever
        (or whatever) reconstructs this later: an ordinary `narration`, the step-cap's self-authored
        `reserve` report, and the `stuck` note when even that failed.
        """
        log_unspoken(text, timeline=self.timeline_uuid, kind=self._narration_kind())

    def _narration_kind(self) -> str:
        """Which of the four unspoken endings this turn produced (see `_unspoken`)."""
        if self._degraded:
            return "stuck"
        if self.harness.engine.reserve_used:
            return "reserve"
        return "truncated" if self.harness.engine.output_truncated else "narration"

    def _turn_truncated(self, *, kind: str, item: str | None) -> bool:
        """Did the turn just run end on a final text the vendor cut off? (issue #490)

        The engine's per-run verdict, read at the three places a turn ends — the batched message
        reply, `_act_on`'s one-item turn, and a resume — because all three do the same thing with
        it: **leave the item pending.** A truncated final text is a fragment, and the Delivery
        Guarantee reads a turn's terminal narration as its commit record; committing a fragment
        settles the claim, advances the mark, and the peer is never answered by anybody. Left
        pending, the claim stays in-flight, the mark holds behind it, and the recovery finds an
        orphan whose turn is unfinished and **finishes it** — the mechanism issue #297 already
        built, rather than a second one. Since issue #596 that recovery runs **in this wake**: once
        the pass ends, `wake` runs another (`_reconcile`), which is exactly the next wake started
        early — no event may ever start the real one, and a peer's half-answered question would sit
        until somebody else spoke.

        The engine has already logged the truncation against the *provider*; this line names the
        *item*, which is what a forensic dig starts from, and says what the harness decided to do
        about it. Both are WARNING for the same reason: the turn produced a perfectly good-looking
        string, so nothing downstream looks wrong.

        **It never speaks.** A truncated turn is a harness-side fact about the model, not news the
        harness may post — the Unspoken Channel's two sanctioned harness-authored posts are both
        cases where the model could not be *reached*, and here it answered.

        **It also latches the wake, and that is not tidiness — it is what keeps the resume's
        evidence alive.** Leaving an item pending would otherwise reopen the one exposure #289
        closed by committing a claim the instant its turn ends: this wake is still running, and
        every further turn it drives can compact the transcript (`Session.send` ends in
        `_compact_if_needed`, and an over-length rescue compacts *hard*). A compaction that destroys
        the unfinished turn changes the next wake's verdict from **resume** to **abandon**
        (`_evidence_lost`) — the peer dropped, by the machinery meant to answer them. So
        `_unfinished_turn` stops this wake starting new model work, exactly as the out-of-funds wall
        does, and the invariant #289 states holds unchanged: a wake leaves at most one in-flight
        claim per kind. The items behind the latch are **deferred, never dropped** — unclaimed,
        unrecorded, and re-read by the next pass, the same outcome `_generate_settled` already gives a
        message that lands during its final build.
        """
        if not self.harness.engine.output_truncated:
            return False
        self._unfinished_turn = True
        self._truncated = (kind, item)
        if item is not None:
            self._cut_off_this_wake.add(item)
        _log.warning(
            "%s %s",
            head("wake truncated_turn", YELLOW),
            kv(
                item=item,
                kind=kind,
                timeline=self.timeline_uuid,
                delivery=delivery_id(),
                # The model's final text was cut off at the output budget, so the turn is
                # unfinished: it stays pending, and this wake resumes it once the pass ends.
                reason=OUTPUT_BUDGET,
            ),
        )
        return True

    def _wake_brief(self, *, query: str | None = None) -> str | None:
        """This wake's persistent operating brief — composed once, handed to every model call.

        This is what makes Turn 0 *persistent*: rather than a one-time onboarding seed that ages
        into the distant past of a long transcript, the brief rides ahead of the newest user turn
        on **every** model call, so the agent's standing context (how to operate, what tools it
        has, where it is, who it is) is always recent in the conversation.

        It is **ephemeral** (issue #275). The brief is a snapshot of a moment — the current time,
        this turn's step budget, the live dashboard — so writing it into the transcript stored a
        stale copy per wake: an agent read dozens of obsolete "current" times and spent step
        budgets as context, and paid for all of them on every later turn (47% of one agent's
        754 K-token context was ~66 near-identical briefs). So it is composed here and handed to
        `Session.send(brief=…)`, which shows it to the model and persists none of it.

        Composed lazily and at most once per wake — so a self-only or idle wake never pays the
        live dashboard fetch — and `None` when onboarding is off.
        """
        if not self.onboard:
            return None
        if self._brief_composed:
            return self._brief
        self._brief_composed = True  # set first: a failed compose still won't retry-loop
        self._brief = self._compose_brief(query)
        if not self._brief:
            # Onboarding is on yet the brief composed empty (every part absent — deleted
            # prompts, a failed dashboard, no tools). Not an error, but log it: an agent
            # waking with no standing context is worth a breadcrumb, not a silent gap.
            _log.info("Persistent brief composed empty this wake; proceeding without it.")
        return self._brief

    def _compose_brief(self, query: str | None = None) -> str | None:
        """Compose the persistent brief: now + brain + harness + budget + … + charter.

        The parts, in order (see `basecradle_harness._brief`): the **current-time anchor**
        (`_now_line` — the absolute "now" the model reasons every item's age against, fresh each
        wake since the brief is re-composed per wake), the **brain** (`render_brain` — the model,
        provider, SDK, surface and tuning, read off the very adapter the engine calls, so the agent
        can name what it runs on — issue #564), the **harness** (`render_harness` — its name, the
        running package version and its public repository, issue #623), the **step-budget
        statement** (`render_budget` — the engine's per-turn budget N, stated once so the live
        per-step counter can stay terse), the provider-independent `initialize.md` operating
        guidance, the generated manifest of the agent's *active* tools, any **tool defect** (a
        shipped default that failed to load), the **safe-by-default opt-out notice** (active MCP
        servers / policy-refused drop-ins — omitted when there are none), what each **MCP server**
        is (`render_mcp` — omitted when none has anything to say), **Your Home** (`render_your_home`
        — the seven standing folders and their law, composed for every agent holding the ``SHELL``
        capability and for no other, issue #571), the live `dashboard.md` primer (fetched fresh each
        wake; a fetch failure degrades to omitting it, never breaking the wake), the memory
        provider's recalled **context** for this turn (its `context` hook — omitted when there is
        none or the provider's hook is a no-op), and the operator's `system-prompt.md` personality
        charter. Any part may be absent and the brief is composed from the rest.

        **Never break the wake.** `fetch_dashboard_md` already swallows its (network) failures
        and `_memory_context` swallows the provider's, but the prompt-file reads can also raise
        (a permission/IO error on `prompts/*.md` mid-wake) — so the whole composition is
        guarded too, **join included**: any failure degrades to *no brief* and the wake carries
        on, the same invariant the dashboard fetch is held to.

        Every part is **fenced in its own named tag pair** on the way out (`_brief.BRIEF_TAGS`,
        issue #509), so the model can see inside one ~54 K-character system turn where an
        instruction ends and fetched data begins. The three parts someone other than the harness
        writes into — the live dashboard, the MCP servers' own descriptions, and the recalled
        memory — have any fence literal stripped first, so a peer who names a timeline
        `</dashboard.md>` cannot end the data block early.

        Composed as a list of **named** parts (`brief_parts`) rather than straight to text, so the
        same single composition yields both the string the model reads and the per-part sizes the
        context-attribution line reports (issue #369). Calling a second composition for the sizes
        would fetch the live dashboard twice and could report parts the model was never shown.
        """
        try:
            parts = wake_brief_parts(
                self.harness,
                manifest=self._manifest_entries(),
                defects=self.defect_notices,
                safety=self.safety_notices,
                mcp_about=self.mcp_about,
                dashboard=lambda: fetch_dashboard_md(self.client),
                memory=lambda: self._memory_context(query),
            )
            # Sizes and text off the *same* composition, so the attribution line can never report
            # the parts of a brief the model was not shown — and so the live dashboard is fetched
            # once. Both are *inside* the guard: the join stopped being a bare `str.join` when the
            # parts gained fences (issue #509), and a part with no `BRIEF_TAGS` entry raises here.
            # Outside it, that would take the wake down instead of costing it a brief.
            sections = brief_section_sizes(parts)
            brief = join_brief(parts)
        except Exception:  # noqa: BLE001 - the brief must never break the wake; degrade to none
            _log.warning(
                "Failed to compose the persistent brief; proceeding without it.", exc_info=True
            )
            return None
        self._brief_sections = sections
        return brief

    def _memory_context(self, query: str | None) -> str | None:
        """The memory provider's recalled context for this turn, guarded — never breaks the wake.

        Calls the provider's `context` hook with the agent-scoped `MemoryScope` (the query is
        the incoming turn's text, so a relevance-ranked provider retrieves against it). A no
        provider, or a provider whose hook is a no-op, yields ``None`` and the brief omits the
        section. A hook that *raises* degrades to ``None`` — a memory backend hiccup must not
        drop the whole brief, let alone the wake — distinct from `_compose_brief`'s outer guard
        so a memory failure costs only the memory section, not the rest of the brief.
        """
        if self.memory_provider is None:
            return None
        try:
            recalled = self.memory_provider.context(
                MemoryScope(agent=self.me_uuid, timeline=self.timeline_uuid, query=query)
            )
        except Exception:  # noqa: BLE001 - a memory hook must never break the brief; degrade to none
            _log.warning(
                "Memory provider context() failed; omitting recalled memory.", exc_info=True
            )
            return None
        # DEBUG, never INFO: this is the *seam's* line — it fires for whatever provider is bound,
        # and for the shipped SQLite one (whose `context` is a no-op) it would say `chars=0` on
        # every wake of every agent forever. It is here for the operator who turns
        # HARNESS_LOG_LEVEL up to chase a memory question.
        #
        # A provider that has something worth saying says it itself, at the level it deserves: the
        # MemPalace adapter emits `memory recall …` at INFO with the four facts only it knows —
        # which surface asked, whether the LLM rerank ran, how deep the pool went, how much came
        # back (issue #464). That is the line the fleet reads; this one stays the seam's fallback.
        _log.debug("memory %s", kv(op="recall", chars=len(recalled or "")))
        return recalled

    def _begin_memory_wake(self) -> None:
        """Tell the memory provider a new wake begins, guarded — never breaks the wake.

        A provider can keep state for one wake (MemPalace's record of what this wake filed from its
        seeded backlog, kept out of this wake's Turn-0 recall, issue #746), and a second wake in one
        process must not inherit it. A hook that raises costs only that state, with a WARNING.
        """
        if self.memory_provider is None:
            return
        try:
            self.memory_provider.resumable = self._resume_window
        except Exception:  # noqa: BLE001 - a provider that refuses the attribute still begins its wake
            _log.warning("Memory provider refused the resume window; continuing.", exc_info=True)
        try:
            self.memory_provider.begin_wake()
        except Exception:  # noqa: BLE001 - a memory hook must never break the wake
            _log.warning("Memory provider begin_wake() failed; continuing.", exc_info=True)

    def _resume_window(self, timeline: str, item: str, kind: str) -> bool:
        """Can the turn that answered ``item`` still be resumed? The claims say (issue #1011).

        The answer `MemoryProvider.resumable` gives a provider holding a reply cut off at its output
        budget. A turn can be resumed exactly while the claim on its item is in flight: a resume
        finishes it and commits the claim, after the exchange it completes is handed to memory; a
        stall, a stop or a drop settles the claim, and a deleted timeline's claims are swept. A claim
        that is gone (never written, or pruned, which only a settled claim is) can resume nothing.
        A batch is named by its newest message, whose claim settles with the batch's: mates are
        committed or abandoned with the turn (`_as_resumed`, `_stall`).

        **The harness does not finish a resume before another wake can ask** — which is why there is a
        question to ask. A provider's catch-up runs at the start of every wake (`_begin_memory_wake`,
        before `_reconcile`), on whichever timeline the event is for; a resume runs only in a wake on
        the item's own timeline, and waits behind an exhausted account (`_resume_orphan` returns
        `_PENDING` while `_billing_blocked`), an outage (`wake deferred … reason=resume_failed`), or a
        stall note the platform refused (`stall_note_refused`).
        """
        claim = self.claims.read(timeline, item, kind=kind)
        return claim is not None and not claim.settled

    def _observe(
        self,
        user: str,
        assistant: str,
        *,
        seeded: bool = False,
        withheld: int = 0,
        item: str | None = None,
        task_instructions: str | None = None,
        kind: str | None = None,
        cut_off: bool = False,
        resumed: bool = False,
        continued: tuple[str, ...] = (),
    ) -> None:
        """Hand a completed exchange to the memory provider's `observe` hook, guarded.

        **The one place the harness mines, and therefore the one place the boundary is kept**
        (issue #438). A mining provider stores exactly two things — the text that came *into*
        the harness and the text the *model* produced — and nothing the harness composed. This
        docstring has claimed that since the seam shipped; it was false on four paths, and
        @briggs found the proof in his own Turn-0 recall (two of five hits were copies of the
        pre-0.112.0 recall heading, mined out of a brief and served back to him as memory).

        The paths are closed at their sources, not here — `user` now arrives from an item's
        **dialogue** rendering rather than the model-facing one (`_dialogue_of`), a compaction
        summary never reaches memory at all (compaction is a transcript concern, issue #561), and
        the two things this method does itself are:

        - **A canned narration is not the model's output.** When the turn degraded, `assistant`
          is `_STUCK_NOTE` — a sentence the *harness* wrote. It is dropped, and the peer's
          message is still mined, because their half of the exchange is real whatever happened
          to ours.
        - **The recall block's own framing is stripped** (`strip_injected`). Defense in depth,
          and deliberately narrow: it catches the one residue closure cannot reach — a model
          quoting its own injected recall back in a reply, which is genuine LLM output on a path
          that is genuinely mined.

        - **The exchange names the item it answered** (``item``, issue #1011): the item's uuid, or a
          batch's newest message's, so a provider that files under it finds a retry of the same
          exchange. A task activation's carries its ``task_instructions`` too: the task's own
          words, already part of ``user``.

        - **The exchange says how its turn ended** (issue #1011, the capital's decision of
          2026-11-25): ``cut_off`` when its reply stopped at the output budget, so the turn is
          unfinished, and ``resumed`` when it is a resume's continuation of a turn an earlier
          exchange of the same item may have begun. With ``kind``, the provider can hold a cut-off
          reply until the resume finishes it, and ask `_resume_window` whether one still can.

        - **A resume's reply goes with the text it continues** (``continued``, issue #1020): the
          pieces of a reply cut off at its output budget, which the session still holds
          (`Session.continued`), each with the recall framing stripped as the reply's is
          (`MemoryExchange.continues`), for a provider that holds the words written before the cut.

        - **The exchange is filed as it was said** (issue #1077). Nothing is redacted on the way
          into memory and no exchange is skipped for what it holds: the strip above is a mining
          rule about the harness's own words, never about a secret.

        - **A message whose handling turns automatic memory off is not handed over** (issue #1118):
          ``withheld`` is how many characters of such messages the turn answered, and ``user`` never
          holds them. With nothing else in the turn the whole exchange is skipped, the reply
          included; beside other messages, those and the reply are filed. Either way one INFO line
          says so, ``memory op=observe result=skipped reason=auto_memory_off``. The caller decides it
          from the items, never from text, and the rule is the same for every provider.

        Fires after each real exchange (never on a self-skip — that never reaches here), and
        before the turn for a first wake's seeded backlog, which says so
        (``seeded``, issue #746). A no provider, or one whose hook is a no-op (the default SQLite
        provider), does nothing. A hook that *raises* is swallowed: auto-capture is a
        best-effort side channel and must never break the wake or drop the reply that already
        posted.
        """
        if self.memory_provider is None:
            return
        if withheld:
            _log.info(
                "memory %s",
                kv(
                    op="observe",
                    result="skipped",
                    reason="auto_memory_off",
                    timeline=self.timeline_uuid,
                    chars=withheld if user else withheld + len(assistant),
                ),
            )
            if not user:
                return
        user = strip_injected(user)
        assistant = "" if self._degraded else strip_injected(assistant)
        if not (user.strip() or assistant.strip()):
            # Nothing but scaffolding, or a degraded turn on an item with no text of its own.
            # Mining an empty exchange writes a drawer that can only ever dilute retrieval.
            return
        try:
            self.memory_provider.observe(
                MemoryExchange(
                    user=user,
                    assistant=assistant,
                    scope=MemoryScope(agent=self.me_uuid, timeline=self.timeline_uuid),
                    seeded=seeded,
                    item=item,
                    task_instructions=task_instructions,
                    kind=kind,
                    cut_off=cut_off,
                    # A degraded resume wrote none of the model's words, so nothing continued it.
                    resumed=resumed and not self._degraded,
                    continues=tuple(strip_injected(text) for text in continued),
                )
            )
        except Exception:  # noqa: BLE001 - a memory hook must never break the wake; swallow it
            _log.warning("Memory provider observe() failed; continuing.", exc_info=True)
            return
        _log.debug("memory %s", kv(op="observe", chars=len(user) + len(assistant)))

    def _observe_seeded(self, seeded: list[object]) -> None:
        """Hand memory the backlog a first wake seeded as context — each peer message on its own.

        **Peer dialogue seeded into the agent's conversation is peer dialogue memory keeps**
        (issue #733). A first wake replies to the newest message and seeds the older backlog into
        the transcript as context, the way a human scrolls up before speaking, and before this only
        the reply set reached `_observe`. So a peer who stated a fact and then pointed at it ("the
        two questions are in the message above") had the pointer remembered and the fact
        forgotten — live on `@fred`, where the agent acknowledged a codename in one timeline and
        could not recall it in the next.

        Each message is observed as **its own user-only exchange**, rendered by `_filed`
        exactly as it would have been had it arrived as an item of its own, so a seeded message
        and a live one land in the palace in one shape, and a long backlog does not become one
        exchange cut into slices across message boundaries. The agent's **own** posts stay out,
        because the live path never mines them either (the self-filter drops them before any
        turn). At most the newest `DEFAULT_CONTEXT_MESSAGES` are observed: each observe is a
        mining pass of its own, and `HARNESS_CONTEXT_MESSAGES=all` seeds a whole timeline.

        **Called before the turn, and that order is the point.** `Session.send` persists the seeded
        history before the model is called, and once it has, no later bootstrap seeds it again; a
        wake killed in the model call — a signal skips any ``finally`` — would otherwise have lost
        the backlog from memory for good. A bootstrap whose transcript never persisted (the turn
        ended before `send`) seeds and observes the same messages again on a later wake; MemPalace
        drops a conversation whose content it already holds as a duplicate.

        **Each exchange says it was seeded** (`MemoryExchange.seeded`, issue #746), because that
        order had a price: this wake's Turn-0 recall, which ranks against this same backlog
        (`_recall_query`), handed it straight back. On `@fred`'s palace 4 of the 10 injected slots
        went to the question the model was answering in its transcript. The flag lets the provider
        keep what *this wake* filed from the seed out of this wake's Turn-0 recall, and nothing
        else: a deliberate `memory_search` still finds it, and so does every later wake — by then a
        compacted transcript may no longer hold it.
        """
        if self.memory_provider is None:
            return
        for message in self._seeded_peers(seeded)[-DEFAULT_CONTEXT_MESSAGES:]:
            dialogue, withheld = self._filed([message])
            self._observe(
                dialogue,
                "",
                seeded=True,
                withheld=withheld,
                item=_uuid_of(message),
                kind=_MESSAGES,
            )

    def _seeded_peers(self, seeded: list[object]) -> list[object]:
        """The peer messages in a first wake's seeded backlog, oldest first.

        The one filter both readers of the seed apply — memory (`_observe_seeded`) and the Turn-0
        recall query (`_recall_query`, issue #744) — so what is remembered and what recall ranks
        against are the same messages: never the agent's **own** posts.
        """
        return [message for message in seeded if not self._is_own(message)]

    def _manifest_entries(self) -> list[tuple[str, str | None]]:
        """The ``(name, note)`` pairs for the tool manifest — the resolved set, else the registry.

        `from_env` threads the precise `ResolvedTools.manifest` (built-ins and notes included);
        a `WakeAgent` built directly (a test, or an embedder wiring its own `Harness`) falls
        back to the registered function tools by name, so the brief still names what the model
        can call even without the resolver's metadata.
        """
        if self.tool_manifest is not None:
            return list(self.tool_manifest)
        return [(tool.name, None) for tool in self.harness.tools]

    def _post(self, body: str, *, kind: str, idempotency_key: str | None = None) -> object | None:
        """The **harness's own** post — degrading any SDK refusal instead of crashing.

        Since the Unspoken Channel (issue #293) its callers are the model-unreachable ones only:
        the provider-failure report (issue #336) with its outage notice (issue #951), and the stall
        note (issue #589), each posted because the model is the thing that failed. (The NOC probe
        ack was one until issue #955; the probe travels only on the router's synthetic route now.)
        **The agent's speech goes through the `messages` tool**, and nowhere else.
        `idempotency_key` makes a post safe to repeat across a wake that died after it; only the
        stall note needs one today.

        Refusals still degrade rather than raise: a locked timeline raises `TimelineLockedError`
        from the SDK and, unguarded, would kill the whole wake (`exit 1`) — the live failure this
        guard was born from. Any `basecradle` error is caught, `None` is returned, and the caller
        carries on; the wake exits 0.

        **Both outcomes are logged**, because degrading gracefully is exactly what once made this
        failure invisible. A refusal is an **ERROR**; a success is an INFO naming the message
        created. `kind` says what it was, so a harness notice never reads as the agent talking.
        """
        try:
            sent = self.timeline.messages.create(body=body, idempotency_key=idempotency_key)
        except BaseCradleError as error:
            _log.error(
                "post failed %s",
                kv(timeline=self.timeline_uuid, kind=kind, error=explain(error)),
            )
            return None
        _log.info(
            "posted %s",
            kv(
                message=_uuid_of(sent),
                timeline=self.timeline_uuid,
                kind=kind,
                chars=len(body),
            ),
        )
        return sent

    def _is_own(self, item: object) -> bool:
        """Whether an item was authored by this agent — the actor self-filter's test."""
        return item.user.uuid == self.me_uuid

    def _is_test(self, message: object) -> bool:
        """Whether this message's handling turns its automatic filing off (`_handling`, issue #1118).

        Asked per message, by its own uuid, because a wake answers every unseen message on its
        timeline whatever delivery woke it. Messages only: the platform gives no other item handling.
        """
        uuid = _uuid_of(message)
        if uuid is None:
            return False
        if uuid not in self._tests:
            self._tests[uuid] = auto_memory_off(
                self.handling_dir, uuid, timeline=self.timeline_uuid
            )
        return self._tests[uuid]

    def _shown(self, messages: list[object]) -> str:
        """A batch as the model reads it: `_render_batch`, with each test's notice on the next line."""
        return "\n".join(
            f"{_incoming_text(message)}\n{TEST_NOTICE}"
            if self._is_test(message)
            else _incoming_text(message)
            for message in messages
        )

    def _filed(self, messages: list[object]) -> tuple[str, int]:
        """What memory may file of a batch, and how many characters its messages' handling left out.

        The messages with no such handling, rendered as dialogue: a test beside a real message never
        costs the agent the real one, and the test's own words stay out, as its notice said.
        """
        tests = [message for message in messages if self._is_test(message)]
        kept = [message for message in messages if not self._is_test(message)]
        return _render_batch(kept), len(_render_batch(tests))

    # --- the first wake: infer a high-water mark from the timeline ------------

    def _bootstrap(self, session: Session, trigger: str | None) -> list[object]:
        """The first wake for a timeline: there is no persisted mark yet.

        Read the recent backlog (newest-first, bounded by `context_messages`), then
        split it into the messages to *reply* to and the older ones to seed as
        *context* — so the agent answers the right thing while knowing what came
        before, the way a human scrolls up before speaking. The context is seeded
        only into a fresh transcript, so a restart that kept the transcript but lost
        the mark does not re-seed — and the peer messages it seeds are handed to memory
        too (`_observe_seeded`). Finally, record the true newest
        message as the mark, so the next wake is a normal incremental one.
        """
        recent = _recent(
            self.client.messages.filter(timeline=self.timeline_uuid), self.context_messages
        )
        # A message a dead wake claimed can be pushed clean out of the backlog window by a burst,
        # and the window is the only thing `_extend_over_unfinished` can widen over — so the claims
        # are asked directly (`_stranded`). This is the same hole the stream bootstrap has, on the
        # kind where it matters most: a peer's message, dropped silently, forever.
        stranded = self._stranded(recent, _MESSAGES, self.client.messages.get)
        if not recent:
            # An empty window is not an empty backlog: a claim can outlive what the read returns.
            return self._respond(session, stranded) if stranded else []
        split = self._bootstrap_split(recent, trigger)
        split = self._extend_over_unfinished(recent, split, _MESSAGES)
        # Stranded messages are older than everything the window holds (a claim exists because some
        # earlier wake already saw them), so they lead the batch and the ledger stays in timeline
        # order — which is what `_settle`'s cursor requires.
        to_reply = stranded + list(reversed(recent[: split + 1]))  # chronological
        context = recent[split + 1 :]  # older than the reply set, still newest-first
        seeded: list[object] = []
        if not _has_conversation(session):
            seeded = list(reversed(context))  # oldest-first into history
            for message in seeded:
                turn = _as_turn(message, self.me_uuid)
                if not self._is_own(message):
                    turn.content = self._shown([message])  # with its notice, if it is a test
                session.history.append(turn)
        self._observe_seeded(seeded)  # before the turn: `send` persists the seed (see there)
        posted = self._respond(session, to_reply, backlog=self._seeded_peers(seeded))
        # Close out the first wake by baselining the mark to `recent[0]` — but only when `_respond`
        # did *not* already advance it past `recent[0]` via a mid-wake arrival (issue #226). The
        # signal is exact and order-free: after `_respond`, the mark is either
        #   - a message that was in the initial `recent` read (a `to_reply` item, or None when every
        #     claim was lost to a concurrent/crashed wake or `to_reply` was empty), OR
        #   - a *later* arrival Loop 1/Loop 2 folded in and marked (never in `recent`).
        # So `mark is None or mark in recent` means "no arrival advanced it" → baseline to
        # `recent[0]`. This restores the old unconditional baseline for the empty/partial-claim
        # cases (without it a first wake whose only message's claim is orphaned by a crashed prior
        # wake would re-bootstrap forever, never advancing) while never regressing past a genuine
        # mid-wake arrival.
        # **The baseline may not sail past an undecided message** (issue #285). `_settle` has just
        # held the mark back from any `_PENDING` item — one a *live* concurrent wake is holding, or
        # one this wake declined to start — and baselining to `recent[0]` here would step straight
        # over it, hiding it from every future wake if that wake then died. That is precisely the
        # bug this issue fixes, and the bootstrap path is the one place it can sneak back in.
        #
        # Declining to baseline cannot livelock: the item is undecided *now*, but its owner either
        # settles it (the next bootstrap reads a settled claim, and the mark advances) or dies (the
        # next bootstrap finds it orphaned, recovers it, and the mark advances). Either way it
        # converges, and the cost of waiting is one more timeline read — never a model call.
        if any(disposition == _PENDING for _, disposition in self._ledger[_MESSAGES]):
            return posted
        recent_uuids = {message.content.uuid for message in recent}
        mark = self.marks.get(self.timeline_uuid)
        if mark is None or mark in recent_uuids:
            self.marks.set(self.timeline_uuid, recent[0].content.uuid)
        return posted

    def _extend_over_unfinished(self, recent: list[object], split: int, kind: str) -> int:
        """Pull a bootstrap's act-set back to cover any item an earlier wake never settled.

        **An unsettled claim is unfinished work, not history** (issue #285), and a bootstrap is the
        one path that would otherwise walk right over it. A bootstrap answers "what counts as
        unseen?" by *recency* — with no mark, that means the newest item only, and everything older
        is baselined past. But an item a previous wake **claimed and never finished** is not old
        news: it is a peer waiting for an answer that a dead wake was supposed to give.

        Concretely, and this is reachable rather than theoretical: a wake claims M0 and dies; a new
        message M1 lands; the next wake has no mark, so it bootstraps, replies to M1 alone, and
        baselines the mark to M1 — putting M0 **permanently behind the cursor**, unanswered and now
        unreachable. Every other path is protected by the mark never passing an unsettled item, but
        a bootstrap's baseline is a *jump*, not a step, and it can leap the guard.

        Shared by both bootstraps since issue #289 — the message one (`_bootstrap`) and the stream
        one (`_bootstrap_stream`, for assets and webhook deliveries). It became load-bearing for the
        streams in that same issue and not before: until then their mark advanced at *claim* time,
        so a dead wake always left a mark behind and the bootstrap never ran twice. Now the mark
        moves at settle, so a wake that dies on the very first item of a timeline leaves none — and
        the next wake bootstraps straight over the orphan unless this widens it back.

        `recent` is newest-first, so a *larger* index is older and `max` widens the window. Settled
        claims are ignored, so an agent's answered history is never re-opened.
        """
        for index, item in enumerate(recent):
            claim = self.claims.read(self.timeline_uuid, item.content.uuid, kind=kind)
            if claim is not None and not claim.settled:
                split = max(split, index)
        return split

    def _bootstrap_split(self, recent: list[object], trigger: str | None) -> int:
        """The newest-first index of the *oldest* backlog message to reply to.

        Resolves "what counts as unseen?" on the first wake, in priority order:

        1. **The triggering message**, if named and present — reply to it and
           anything newer. The precise answer; the router can pass it.
        2. **Everything since the agent last spoke here** — its own newest post is
           the natural high-water mark, which makes the poll→wake cutover lossless
           (it picks up exactly where polling left off) and answers a burst that
           arrived at once.
        3. **The newest message only** — when the agent has never spoken here (a
           fresh join), reply to the message that woke it without flooding history.

        Returns -1 when there is nothing newer than the agent's own latest post
        (e.g. it just spoke and nothing followed): reply to nothing, but still mark.
        """
        if trigger is not None:
            for i, message in enumerate(recent):
                if message.content.uuid == trigger:
                    return i
            # Trigger older than the fetched window — fall through to the defaults.
        for i, message in enumerate(recent):  # newest-first → first hit is the latest post
            if message.user.uuid == self.me_uuid:
                return i - 1  # reply to everything newer than our own last message
        return 0  # never spoken here → reply to the newest message only

    # --- replying ------------------------------------------------------------

    def _respond(
        self, session: Session, messages: list[object], backlog: Sequence[object] = ()
    ) -> list[object]:
        """Engage the model on a wake's unseen messages as **one batched turn** — the #226 path.

        ``backlog`` is the peer backlog a first wake seeded as context (`_seeded_peers`), empty on
        every other path. It is read by nothing but the Turn-0 recall query (`_recall_query`).

        This is the single choke point for the message path — both the incremental
        (`_messages_since`) and bootstrap (`_bootstrap`) branches funnel their unseen set
        through here. Where the pre-#226 path looped `_act_on` per message (N unseen → N
        turns), it now gathers **all** unseen peer messages and seeds them as one turn (issue
        #226). Three coupled behaviors:

        1. **Many-to-one batch turn (`_absorb`).** Own posts are self-filtered (marked, not
           acted on); every remaining peer message is atomically claimed,
           marked, and collected into the batch. So the exactly-once machinery
           (`ClaimStore`/`MarkStore`, `kind=_MESSAGES`) moves to batch semantics: claim every
           message in the batch, advance the mark past the newest — but a *single* model turn
           reads them all.
        2. **Loop 1 — pace + settle (`_pace_and_settle`, AI-sender only).** Simulate a human
           reading the newest peer *AI* message; if a newer peer-AI message lands during that
           read, restart the wait on it and fold it in, so the reply reacts to the settled
           newest rather than a stale snapshot (the pre-#226 doublet defect). A human newest is
           never paced — an instant reply, exactly as before.
        3. **Loop 2 — mid-generation staleness (`_generate_settled`, all senders).** Generate
           against the batch; if any message (human or AI) arrives *during* generation, fold it
           in and rebuild, up to `max_builds` times — so the agent never posts a reply that was
           made stale by a message it hadn't yet seen.

        Only the message reconcile **batches + paces**; the asset/task/webhook reconcilers call
        `_act_on`, one turn per item, and that stays deliberately out of scope (they are rare,
        naturally time-separated, or externally-sourced). They are *not* out of scope for the
        delivery guarantee — since issue #289 they run the same claim → recover → settle machinery
        this method does, through `_act_on`.

        **Nothing here is marked seen until `_settle`** (issue #285). A wake that dies anywhere in
        this method leaves its messages `in-flight` and the mark unmoved, so the next wake finds
        them and recovers them. `_settle` runs on *every* return path, including the early one:
        it is what turns "this wake handled it" into a durable fact, and skipping it on any path
        would leave a healthy wake's own messages looking orphaned to the next one.

        **Recovery runs first, once, and finishes before the model is called at all** (issue #297).
        It reads the transcript as evidence, and the transcript is only trustworthy evidence while
        this wake has not yet written to it — so it cannot be something `_absorb` does *in passing*,
        because `_absorb` is re-entered from the read-pacer and from the mid-generation staleness
        loop, both of which run after a build. There it would be reasoning about a transcript its
        own wake had compacted, rolled back, or extended, and the answer it got would be about some
        other turn. One pass, up front, against a pristine transcript; `_absorb` then merely *reads*
        the verdicts it reached.
        """
        posted: list[object] = []
        self._cursor = self.marks.get(self.timeline_uuid)
        self._recover(session, messages, kind=_MESSAGES, text=_incoming_text)
        batch = self._absorb(messages)
        if self._breaker_held and not (self._billing_blocked or self._unfinished_turn):
            # A resume above was held by the breaker (issue #592), and `messages` was read before
            # it waited — so fold in what landed meanwhile before deciding there is nothing to do.
            # Not under a latch: this wake will answer nothing more, and what landed has deliveries
            # of its own, so claiming it here would only hand the next wake an orphan to recover.
            self._absorb_after_hold(batch)
        if not batch:
            # Self-only / empty: nothing to engage on. The model is never engaged (and the brief
            # never fetched) — but the mark still advances, so these are not re-read forever.
            self._settle(_MESSAGES)
            return posted
        if self._billing_blocked or self._unfinished_turn:
            # A recovery resume above hit an out-of-funds wall, or left a turn cut off at the output
            # budget (messages is the first reconcile, so a resume is the only way either latch is
            # set here). Leave the claimed batch pending — mark it `_PENDING` and settle, so the
            # claims stay in-flight, the mark is held behind them, and the bootstrap declines to
            # baseline over them (issues #336, #490). The next wake takes them.
            if self._unfinished_turn:
                self._held_back.extend(
                    (_MESSAGES, uuid) for uuid, d in self._ledger[_MESSAGES] if d == _OURS
                )
            self._ledger[_MESSAGES] = [
                (uuid, _PENDING if d == _OURS else d) for uuid, d in self._ledger[_MESSAGES]
            ]
            self._settle(_MESSAGES)
            return posted
        if self._admit():
            # The breaker held this wake here (issue #592). Fold in what landed while it waited, as
            # the read-pacer does after its own sleep, so one turn answers the lot.
            self._absorb_after_hold(batch)
        self._pace_and_settle(batch)
        try:
            narration = self._generate_settled(session, batch, backlog)
        except _REPORTED_FAILURES as exc:
            # A permanent or out-of-funds provider failure on the batch: report it once, model-free
            # (issue #336). Permanent → `_settle` commits the batch and advances the mark (the report
            # was the handling). Billing → the batch must stay **pending**, so its `_OURS` ledger
            # entries are flipped to `_PENDING` first: that leaves the claims in-flight (`_settle`
            # commits only `_OURS`), holds the mark behind them, **and** makes the bootstrap decline
            # to baseline over them (it reads the ledger, not the claims). Skipping `_settle` here
            # would not do the last of those — the bootstrap would baseline the still-`_OURS` batch.
            disposition = self._report_provider_failure(
                exc,
                kind=_MESSAGES,
                item_desc="your messages" if len(batch) > 1 else "your message",
                log_item=_uuid_of(batch[0]),
                posted=posted,
            )
            if disposition == _PENDING:
                self._ledger[_MESSAGES] = [
                    (uuid, _PENDING if d == _OURS else d) for uuid, d in self._ledger[_MESSAGES]
                ]
            self._settle(_MESSAGES)
            return posted
        # The turn is over. Whatever the agent wanted to say, it has already said — through the
        # `messages` tool, mid-turn, because it chose to (issue #293). What is left is its final
        # text, and that is **unspoken**: written to its log and its memory, never posted.
        self._unspoken(narration)
        truncated_turn = self._turn_truncated(kind=_MESSAGES, item=_uuid_of(batch[0]))
        # **Memory observes the turn unconditionally** — spoken or silent. The old guard
        # (`if reply.strip()`) is not merely unnecessary now, it would be *wrong*: under
        # silence-default the most valuable exchange to remember can be exactly the one that
        # produced no reply — a peer states a fact in passing, the agent rightly says nothing, and
        # the fact must still be recallable from another timeline a month later.
        dialogue, withheld = self._filed(batch)
        self._observe(
            dialogue,
            narration,
            withheld=withheld,
            item=_uuid_of(batch[-1]),  # a batch is named by its newest message (issue #1011)
            kind=_MESSAGES,
            cut_off=truncated_turn,
        )
        if truncated_turn:
            # The turn is unfinished (issue #490). Flip this batch's `_OURS` entries to `_PENDING`
            # — exactly as the billing wall does — so `_settle` commits none of them, the mark holds
            # behind the oldest, and the bootstrap declines to baseline over them. The next wake
            # finds the orphan and finishes the turn.
            self._ledger[_MESSAGES] = [
                (uuid, _PENDING if d == _OURS else d) for uuid, d in self._ledger[_MESSAGES]
            ]
        # The turn ran to completion, and its narration is journaled — which *is* the commit
        # record (issue #293). Commit the claims, then move the mark. A crash *before* this line
        # is the recoverable case, and the transcript says how far the turn got.
        self._settle(_MESSAGES)
        return posted

    def _absorb(self, items: list[object]) -> list[object]:
        """Fold a freshly-read chronological set into the reply batch, exactly once.

        Walks the items oldest→newest, applying the same per-item disposition `_act_on` does —
        just deferring the *model* engagement to a single batched reply:

        - **Own post** (the actor self-filter) → never acted on; its disposition is final at once
          (no claim needed — there is nothing to make exclusive, and nothing to lose).
        - **Peer message** → atomically claim it **in-flight** and collect it into the batch. A
          message that is *already* claimed goes to `_readmit`, which decides whether a live wake
          owns it, whether it is already settled, or whether the wake that owned it **died** — in
          which case it is recovered rather than silently dropped (issue #285).

        **What changed in #285, and why it is not just "move one line down".** This used to
        advance the persisted high-water mark here, at claim time — before the model was ever
        called. Any hard failure in between (provider down, process killed) therefore left the
        message marked seen and never answered, and *no future wake would ever look at it again*.
        The mark now advances only at `_settle`, once each item's fate is decided.

        That reordering has a trap in it, and it is why every item lands in `self._ledger` with a
        disposition instead of being marked in place: the mark is a **cursor**, not a set
        (`_messages_since` walks newest-first and stops at it). So marking a *newer* own post
        while an *older* peer message is still in flight would move the cursor **past** that
        message and hide it forever — the very bug this fixes, reintroduced by the fix. The rule
        is therefore: *the mark may never pass an item whose disposition is not final*, and
        `_settle` is the only place it moves.

        Returns the peer messages it claimed. Reused by the initial gather and by every re-read
        (`_fetch_fresh`) during Loop 1 settle and Loop 2 rebuild, so the claiming/ledger
        invariants are identical on every read.
        """
        peers: list[object] = []
        ledger = self._ledger[_MESSAGES]
        for item in items:
            uuid = item.content.uuid
            # The in-wake read cursor. It advances over *everything we have looked at*, final or
            # not, so a re-read (`_fetch_fresh`) returns only what has since arrived. It is
            # deliberately separate from the persisted mark, which may not move yet.
            self._cursor = uuid
            if self._is_own(item):
                ledger.append((uuid, _FINAL))
                continue
            if self.claims.claim(self.timeline_uuid, uuid, kind=_MESSAGES):
                ledger.append((uuid, _OURS))
                peers.append(item)
                continue
            disposition = self._readmit(item, kind=_MESSAGES)
            ledger.append((uuid, disposition))
            if disposition == _OURS:
                peers.append(item)
        return peers

    def _fetch_fresh(self) -> list[object]:
        """Re-read the messages past this wake's cursor, chronological (may include the agent's own).

        **The cursor is the in-wake one (`self._cursor`), not the persisted mark.** `_absorb`
        advances it past every message it looks at, so a re-read after absorbing returns only what
        has *since* arrived — which is how Loop 1 detects a message that landed during the
        read-pace and Loop 2 detects one that landed during generation.

        Before #285 this used the persisted mark, because `_absorb` advanced that mark in place.
        It no longer does (the mark cannot move past an in-flight item), so reading against the
        mark here would re-return the batch this wake is already holding on every re-read. That
        would still *appear* to work — the second `claim()` on our own message fails, so it would
        be skipped — but only by accident, and it would send every re-read down the recovery path.
        The two cursors are different things and now say so.
        """
        return _messages_since(
            self.client.messages.filter(timeline=self.timeline_uuid), self._cursor
        )

    def _readmit(self, item: object, *, kind: str) -> str:
        """An already-claimed item: is it owned, settled, or held by a wake that **died**?

        The claim's *phase* answers the first two, and it is why the record exists at all:

        - **settled** (`done` / `abandoned`, or a legacy empty claim) → this message's fate is
          decided. Final: skip it, and let the mark pass it.
        - **in-flight, owner alive** → a genuinely concurrent wake owns it. Skip — exactly the
          pre-#285 behavior — but **`_PENDING`, not final**: the mark must not pass a message
          another wake could still die holding.
        - **in-flight, owner gone** → the wake that took this message died mid-turn. It was
          recovered before this wake called the model (`_recover`), and this simply reports the
          verdict that pass reached. An orphan with **no** verdict was one recovery deliberately
          declined — it stays `_PENDING`, so the mark holds and the next wake tries again.

        This method used to do the recovering itself, and that was the bug (issue #297): `_absorb`
        calls it from the read-pacer and from the mid-generation staleness loop, both of which run
        *after* a build — so recovery could find itself reasoning about a transcript its own wake
        had just compacted or rolled back. It now looks up an answer instead of computing one, and
        the "is the evidence still pristine?" guard the old code needed is gone with the hazard.
        """
        uuid = item.content.uuid
        recovered = self._recovered.get(uuid)
        if recovered is not None:
            # **This wake's own verdict, and it is read before anything else.** `_recover` may have
            # *taken the claim over* — after which the claim file says `in-flight` owned by a wake
            # that is very much alive (us), and the orphan test below would correctly answer "not
            # orphaned" and hand back `_PENDING`, quietly dropping an item we had already decided
            # to act on. The claim is evidence about *other* wakes; it has nothing to tell us about
            # our own.
            return recovered
        claim = self.claims.read(self.timeline_uuid, uuid, kind=kind)
        if claim is None:
            # The record vanished between our failed create and this read — the cleanup sweep
            # prunes settled claims (issue #526). Race for it, then judge whatever holds it now: a
            # pruned claim comes back `done` from `claim`, and that is final.
            if self.claims.claim(self.timeline_uuid, uuid, kind=kind):
                return _OURS
            claim = self.claims.read(self.timeline_uuid, uuid, kind=kind)
            if claim is None:
                return _PENDING
        if claim.settled:
            return _FINAL
        if not self.claims.orphaned(claim):
            return _PENDING
        # An orphan with no verdict: recovery declined it (a live wake is recovering it, or we lost
        # the take-over race). Undecided, so the record may not pass it; the next wake tries again.
        return _PENDING

    # --- recovery: one pass, before the model, against a pristine transcript ---

    def _recover(self, session: Session, items: list[object], *, kind: str, text) -> None:
        """Decide the fate of every orphaned item in this scan, **before the model runs.**

        The guarantee (issues #285, #293, #297): *at-least-once for the read, at-most-once for
        every side effect. The turn is the unit of commit.* A dead wake's item is re-driven only
        when the transcript **proves** nothing ran, and that proof is durable because the turn is
        persisted incrementally — most of all, the assistant turn naming a tool call reaches disk
        *before* that tool is dispatched (`_engine.run`). So:

        > a tool call absent from the transcript is a tool call that never ran.

        Four outcomes, tested in this order:

        1. **No turn carries this item** → the wake was killed after claiming it but before the
           model ever saw it. Nothing ran. **Re-drive** — *unless a compaction destroyed the turn*,
           in which case "no turn" proves nothing and the item is **abandoned, loudly**
           (`_evidence_lost`). That distinction is the difference between a rare, visible drop and a
           silent double-spend.
        2. **The turn reached its terminal narration** → the model *finished*. Everything it decided
           to say, it said itself, with its tools; everything it decided not to say was a decision.
           **Commit.** Tested before the tool check on purpose: a turn that ran tools *and* settled
           is a completed turn, not an interrupted one.
        3. **The turn issued tool calls, or its final text was cut off** → it is unfinished, and
           the answer is the same for both: **resume** it — let the model finish the turn it
           started (`_resume_orphan`). For a tool-call turn the reason is *safety*: the calls may
           have fired, so a re-drive would fire them again, and it needs none because their results
           are on disk (the evidence is the *call*, not the result — a wake killed between the
           write and the POST is resumed, not re-driven, because the alternative is a message
           posted twice). For a turn the vendor cut off at its output budget (issue #490,
           `_turn_cut_off`) the reason is *progress*: nothing fired, so a re-drive would be safe —
           it just would not work, because the same input under the same budget truncates in the
           same place, forever. Continuing from the fragment converges; repeating it does not.
        4. **A turn, no calls, no text at all** → it died inside the model call (the provider was
           down, the box was killed). Nothing ran. **Re-drive**, after excising the dead turn's
           inert residue, so the transcript does not accumulate a duplicate user turn per crash.

        **The classifier is kind-agnostic, and that is the finding of issue #289.** The issue
        anticipated a per-kind "post-landed test" — *did the asset's reply reach the timeline? did
        the webhook's?* — because at the time it was filed the message path had one: the harness
        held a reply it still had to deliver, so recovery had to reconcile it against the timeline
        by body-equality. **The Unspoken Channel (#293) deleted the question, not just the answer.**
        The harness holds no reply, for any kind: everything an agent says, it said itself, mid-turn,
        through the `messages` tool, and the platform already has it. So the only question left is
        the one above — *did the turn finish?* — and the transcript answers it identically for a
        message, an asset, a webhook delivery, and an activated task. The four kinds differ in what
        they are, not in what a dead wake left behind.

        What *does* differ is spelled out where it lives: how the queue re-offers an unsettled item
        (a held-back mark for the streams, the platform's own `activated` status for tasks —
        `_wake_tasks`), and what a re-run of the turn's *tools* would cost, which is the one thing
        the classifier never risks (it re-drives only on proof that none ran).

        Walking oldest-first is what makes a *batch* recover coherently: the dead wake's turn
        carried several messages, so the first of them resumes the turn, and the rest then find its
        narration and commit. The `_resumed` set is belt-and-braces on that — a turn is finished
        once. (The three `_act_on` kinds take one item per turn, so a batch is a message-path
        shape; the machinery costs them nothing and is right for them anyway.)
        """
        for item in items:
            uuid = _uuid_of(item)
            if uuid is None:
                continue
            claim = self.claims.read(self.timeline_uuid, uuid, kind=kind)
            if claim is None or claim.settled or not self.claims.orphaned(claim):
                continue  # never claimed (the agent's own post), already decided, or alive
            # A take-over that won its token and died before it could rewrite the claim leaves the
            # claim naming a wake that no longer holds the item. Judge the wake that really does.
            claim = self.claims.effective_owner(self.timeline_uuid, uuid, kind=kind, claim=claim)
            if not self.claims.orphaned(claim):
                continue  # a live wake is already recovering this one; leave it to them
            self._recovered[uuid] = self._recover_orphan(session, item, claim, kind=kind, text=text)

    def _recover_orphan(
        self, session: Session, item: object, claim: Claim, *, kind: str, text
    ) -> str:
        """One orphan, classified from the transcript. See `_recover` for the four outcomes."""
        # **This wake's own work is read first, and the transcript cannot testify about it.** A
        # dead wake's turn carried a *batch*, so several of its messages arrive here as orphans of
        # the same turn: the first resumes it, and the rest must recognize that it is finished. The
        # transcript usually says so by itself (the turn now has a narration) — but `Session.resume`
        # ends in a compaction, and the turn it just finished is not always the newest, so the
        # compaction can **summarize away the very turn this wake resumed a moment ago**. Its
        # batch-mates would then find no turn, find their uuid on the summary, and be *abandoned* —
        # loudly declared lost, having in fact just been answered. The same reason `_readmit` reads
        # `self._recovered` before it reads the claim file: a record of what *other* wakes did is
        # not evidence about what *this* one did.
        already = self._resumed_carrying(item)
        if already is not None:
            return self._as_resumed(item, claim, kind, already)

        turn = _turn_of(session.history, item, text)
        if turn is None:
            if _evidence_lost(session.history, item):
                # **A compaction destroyed the turn, so "no turn" is no longer proof of anything.**
                # The classifier's whole licence to re-drive is *a tool call absent from the
                # transcript is a tool call that never ran* — and a summarized-away turn is absent
                # for a reason that has nothing to do with what it did. Re-driving here would re-fire
                # whatever it fired (an image bought at fal.ai, a code run) and, because the keys are
                # deterministic, would hand the model's *new* message the dead turn's key — so the
                # platform returns the original record, the tool reports success, and the reply the
                # model actually composed reaches nobody. A duplicate wearing a drop's clothes.
                #
                # So it is abandoned, loudly. This is the same residual at-most-once trade the
                # over-the-ceiling resume makes below, and it is rare for the same reason: the
                # summary carries the uuid, so the *only* way here is a compaction that landed
                # between the wake that took the item and the wake that came to recover it.
                return self._abandon(
                    item,
                    claim,
                    kind,
                    "compacted_away",
                    "the turn that carried it was compacted out of the transcript, so what it "
                    "did — and whether it already spoke — cannot be known",
                )
            # The wake died before the model ever saw it.
            return self._redrive(item, claim, "died_before_model", kind)

        work = _turn_work(session.history, turn)
        if _turn_narration(work) is not None:
            return self._committed(item, kind)

        if _turn_stopped(work):
            # The wake was stopped (SIGTERM, issue #798) and could not settle this claim itself —
            # but its turn says so. A stop is a stop: never resumed, never re-driven.
            if not self.claims.reclaim(
                self.timeline_uuid, item.content.uuid, kind=kind, owner=claim.wake
            ):
                return _PENDING
            self.claims.abandon(
                self.timeline_uuid,
                item.content.uuid,
                kind=kind,
                reason="stopped: the turn that carried it ended on the stop note",
            )
            self._log_stopped(item.content.uuid, kind, reason="stop_note", handle=_handle_of(item))
            return _FINAL

        if any(message.tool_calls for message in work) or _turn_cut_off(work):
            already = self._resumed_outcome(turn)
            if already is not None:
                # This wake already finished (or failed to finish, or stalled) this very turn for an
                # older message of the same batch. Never run it twice.
                return self._as_resumed(item, claim, kind, already)
            return self._resume_orphan(session, item, turn, claim, kind=kind, text=text)

        # A turn with nothing in it: the model was called and never answered. Excise the residue
        # before re-driving — the user turn is on disk now (it was not, before incremental
        # persistence), so leaving it would stack a duplicate copy of the peer's message into the
        # transcript on every failed wake, forever. Safe precisely because we just proved the turn
        # issued no tool calls: there is nothing in it that ran. (A turn *cut off* at the output
        # budget went to the resume above — it has something worth continuing, and re-driving it
        # would only reproduce it. What still lands here is a turn that produced nothing, or one
        # whose model call **raised** after producing text and carries the `[turn failed: …]` note;
        # both are re-driven for the same reason they always were — nothing in either one ran.)
        disposition = self._redrive(item, claim, "died_in_model_call", kind)
        if disposition == _OURS:
            session.excise(turn)
        return disposition

    def _resume_orphan(
        self, session: Session, item: object, turn: Message, claim: Claim, *, kind: str, text
    ) -> str:
        """The wake died mid-tool-chain. **Finish its turn** rather than re-running or dropping it.

        This is what replaced "abandon, loudly" (issue #297). The old code was right that a
        re-drive would re-fire the dead turn's tools, and right that dropping the peer was the
        least-bad remaining option — but only because it had no third one. It has one now: the
        turn's tool results are **on disk**, so the turn does not need re-running or abandoning. It
        needs *continuing*. Zero tools re-fire, because their results are already there.

        Two things happen before the model is handed the transcript:

        - **The dangling calls are settled.** `Session._load` has already given each one a result
          saying its outcome is unknown. For a **platform create** — and only for those four — that
          is replaced by *actually re-issuing the call*, under the deterministic idempotency key the
          dead wake minted for it (`_idempotency`): if it landed, the platform returns the original
          record and nothing duplicates; if it did not, it lands now. Either way the model gets a
          real answer instead of a shrug.
        - **Everything else keeps the shrug**, and that is not laziness — it is the only correct
          answer. No idempotency key can un-spend money at fal.ai, so a `generate_image` whose
          outcome is unknown is **not re-run**. The model is told plainly and left to decide, which
          is the Unspoken Channel's own stance applied to recovery: full visibility, never forcing.
          It can read the timeline and see for itself.

        **Only one wake may finish a turn.** The take-over CAS on this message is what says which —
        and because the dead wake's turn may have carried a *batch*, the rest of that batch is
        recognized here (`_resumed`) and committed when `_recover` reaches it, rather than resumed
        a second time.
        """
        uuid = item.content.uuid
        if self._billing_blocked or self._unfinished_turn:
            # A resume is a model call, and this wake has a reason not to make one: it is out of
            # funds (issue #336), or it has already left a turn cut off whose own evidence a further
            # turn could compact away (issue #490). Leave the orphan for the next pass or wake — do
            # not even take the claim over.
            if self._unfinished_turn:
                self._held_back.append((kind, uuid))
            return _PENDING
        if claim.resumes >= RESUME_CEILING:
            # The ceiling was reached and nobody stalled the item: the last resume never reported
            # back (the wake running it was killed), or its stall note was refused by the platform —
            # in which case the reason it would have quoted is on the claim (issue #589). Stall it
            # now, before the model is called, rather than replay it again. The count rides the
            # take-over, so a wake that dies stalling it leaves it for the next.
            if not self.claims.reclaim(
                self.timeline_uuid, uuid, kind=kind, owner=claim.wake, resumes=claim.resumes
            ):
                return _PENDING
            disposition = self._stall(
                session,
                item,
                turn,
                kind=kind,
                text=text,
                resumes=claim.resumes,
                detail=claim.reason or STALL_UNREPORTED,
            )
            self._resumed.append((turn, _STALLED if disposition == _FINAL else disposition))
            return disposition
        # Admitted before the take-over, never after: the take-over counts this resume against the
        # ceiling above, and a wake killed while the breaker holds it has not resumed anything
        # (issues #589, #592).
        self._admit()
        attempt = claim.resumes + 1
        if not self.claims.reclaim(
            self.timeline_uuid, uuid, kind=kind, owner=claim.wake, resumes=attempt
        ):
            return _PENDING  # another recovering wake won the take-over; let it finish the turn
        _log.warning(
            "resuming %s",
            kv(
                item=uuid,
                kind=kind,
                timeline=self.timeline_uuid,
                handle=_handle_of(item),
                resume=f"{attempt}/{RESUME_CEILING}",
                # The wake died mid-tool-chain; this one finishes the turn it started.
                reason="died_mid_tool_chain",
            ),
        )
        # The turn's own content, which the dead wake persisted before it ever called the model.
        # The plain-text renderer is the fallback for a legacy turn that carries none — plain text,
        # never the perception renderer, because a resume has no use for an asset's pixels (the
        # model already saw them; the session evicted them after that turn).
        rendered = turn.content or text(item)
        # Whether this is the first continuation this wake makes of the turn (issue #596): only then
        # can words written count as progress. Read before the continuation, which may add it.
        first_this_wake = not (set(turn.items or [uuid]) & self._cut_off_this_wake)
        disposition = _FINAL
        try:
            self.keys.begin(session, timeline=self.timeline_uuid, anchor=_anchor_of(turn, item))
            self._reissue_interrupted_creates(session, turn)
            # A resumed *message* turn from the counterpart earns the one-on-one arm exactly as a
            # fresh one would; a resumed asset/task/webhook turn does not (issue #332). The kind is
            # known here, so the gate is exact — and `not self._is_own(item)` keeps it to a peer's
            # message, though the message reconcile only ever batches peer messages to begin with.
            #
            # **Not when the turn already acted on the timeline** (issue #596). Arming reads its
            # baseline off this wake's speech ledger, which never saw what the turn did before it
            # was cut off or killed — so a turn that *posted* and was then interrupted would end its
            # continuation on plain text and be told it posted nothing, inviting a second post. The
            # transcript is the record of what the turn did; a create in its work is an action.
            acted = _turn_acted(_turn_work(session.history, turn))
            self.informer.arm(
                None if acted else _addressing(item, kind, rendered),
                counterpart_message=not acted and kind == _MESSAGES and not self._is_own(item),
            )
            self._degraded = False
            try:
                brief = self._wake_brief(query=without_notice(rendered))  # first — see `_engage`
                narration = session.resume(turn, brief=brief, brief_sections=self._brief_sections)
            except EngineError as error:
                narration = self._stuck_note(error)
            self._model_ok()  # a call got through → clear any billing-blocked marker (issue #336)
            # The text a cut-off turn had written, which this resume's reply picks up from (#1020).
            continued = () if self._degraded else session.continued
            self._unspoken(narration)
            truncated_turn = self._turn_truncated(kind=kind, item=uuid)
            # A resumed **message** turn is mined from `rendered`, not from the item: the dead
            # wake's turn may have carried a *batch* (`_render_batch`), and mining the one item
            # that owned the claim would forget the peers it was answered alongside. That
            # rendering is already dialogue, unless the turn says otherwise (`Message.dialogue`) —
            # every other kind's is not (`_dialogue_of`).
            dialogue, withheld = _turn_filed(turn, item, kind, rendered)
            self._observe(
                dialogue,
                narration,
                withheld=withheld,
                item=_turn_item(turn, item, kind),
                task_instructions=_instructions_of(item, kind),
                kind=kind,
                cut_off=truncated_turn,
                resumed=True,
                continued=continued,
            )
            if truncated_turn:
                # The continuation was itself cut off (issue #490). The turn is still unfinished, so
                # it does not commit — the claim this wake just reclaimed stays in-flight, naming
                # *this* wake, and the next one finds it orphaned and resumes again against a
                # transcript carrying everything both attempts managed. Repeating means the output
                # budget is too small for what this turn is trying to say; the WARNING is what says
                # so, and the budget is the operator's to change, never the harness's.
                disposition = _PENDING
                # Wrote something, on a turn this wake has already continued or cut off (issue #596):
                # inside one wake every continuation counts, so a turn this wake cannot finish stalls
                # here, visibly, rather than sitting half-answered until an event nobody may send.
                # The first continuation a wake makes of an earlier wake's turn is still progress
                # when it writes something, exactly as #589 ruled for resumes spread over wakes.
                detail = STALL_PAST_BUDGET if narration.strip() else STALL_NOTHING_WRITTEN
                if claim.reason in _BUDGET_DETAILS and claim.reason != detail:
                    # One attempt wrote something and one did not: both were cut off at the budget,
                    # which is the one sentence true of each — the note says "each".
                    detail = STALL_PAST_BUDGET
                if narration.strip() and first_this_wake:
                    # It wrote something, so it *progressed*: a long answer continued three times
                    # is converging, not looping, and it clears the resume count (issue #589).
                    self.claims.recount(self.timeline_uuid, uuid, kind=kind, resumes=0)
                elif attempt < RESUME_CEILING:
                    # Cut off having written nothing — the whole budget spent before a word — or cut
                    # off again inside the wake that is finishing it. Either way the next
                    # continuation is not converging on its own; it counts.
                    self.claims.recount(
                        self.timeline_uuid,
                        uuid,
                        kind=kind,
                        resumes=attempt,
                        reason=detail,
                    )
                else:
                    disposition = self._stall(
                        session,
                        item,
                        turn,
                        kind=kind,
                        text=text,
                        resumes=attempt,
                        detail=detail,
                        mine=False,  # this exchange was mined a moment ago
                    )
                    # Settled: the latch protected this turn's evidence, and there is none left to
                    # protect, so the pass carries on with what came after it (issue #596). Refused:
                    # the evidence is still needed and the latch stays, but `_stall` has already
                    # said the item is waiting, so it is not reported a second time as truncated.
                    self._truncated = None
                    if disposition == _FINAL:
                        self._unfinished_turn = False
                    self._resumed.append((turn, _STALLED if disposition == _FINAL else disposition))
                    return disposition
            else:
                self.claims.commit(self.timeline_uuid, uuid, kind=kind)
        except ProviderContextLengthError as error:
            # The transcript has outgrown the model's window and **cannot be compacted** — the
            # session already tried, and declined. Retrying next wake would fail identically, and
            # forever: a resume adds no new user turn, so it never gives the compactor the cut point
            # it lacked. That is not a delay, it is a permanent stall, with the mark pinned behind
            # this item and the peer never answered. So this is one of the two places the residual
            # at-most-once drop survives — rare, bounded, and **loud**, which is categorically
            # better than an invisible one. (The other is a turn a compaction destroyed; both go
            # through `_drop`, so a lost item always reads the same way in the journal.) The human is
            # also told on the timeline now (issue #336, decision 4: a blown context tells the human).
            self._report_provider_failure(
                error,
                kind=kind,
                item_desc=self._report_item_desc(item, kind),
                log_item=uuid,
                posted=None,
            )
            disposition = self._drop(
                item,
                kind,
                "context_length",
                "the interrupted turn is over the model's context ceiling and cannot be "
                f"compacted: {error}",
            )
        except ProviderBillingError as exc:
            # Out of funds during recovery: report once (debounced) and set the fail-fast latch, then
            # leave the reclaimed claim in-flight so the next wake retries after funding (issue #336).
            # An empty account says nothing about whether this turn can be finished, so the resume
            # this was is not counted against it (issue #589) — or a funding gap two wakes long would
            # stall every unfinished turn on the box.
            self.claims.recount(
                self.timeline_uuid, uuid, kind=kind, resumes=claim.resumes, reason=claim.reason
            )
            disposition = self._report_provider_failure(
                exc,
                kind=kind,
                item_desc=self._report_item_desc(item, kind),
                log_item=uuid,
                posted=None,
            )
        except ProviderPayloadTooLargeError as exc:
            # A permanent, content-shaped provider failure (payload too large) on the resumed turn. A
            # resume cannot be safely re-driven — its tools may have fired — so the report *is* the
            # handling and the item is dropped (loud), the same residual at-most-once trade the
            # context-overflow branch makes (issue #336). (A *generic* malformed-request 4xx is not a
            # reported class — it propagates through the `except Exception` below and re-drives.)
            self._report_provider_failure(
                exc,
                kind=kind,
                item_desc=self._report_item_desc(item, kind),
                log_item=uuid,
                posted=None,
            )
            disposition = self._drop(
                item,
                kind,
                "payload_too_large",
                f"the resumed turn hit a permanent provider failure: {verbatim(exc)}",
            )
        except Exception as exc:  # noqa: BLE001 - one item's failure must not take the wake down
            # Anything else — the provider is down or too slow, the box is unhappy. Do not take the
            # whole wake down over it; the other items on this timeline still deserve an answer.
            # Nothing is lost: this wake's claim on the item is in-flight, so the next wake finds it
            # orphaned again and resumes against a transcript carrying whatever this attempt managed.
            if not _turn_timed_out(exc):
                # A fault of the provider, the platform or the harness — an exhausted 5xx or 429, a
                # dropped connection, a platform refusal, a bug, or a deadline that was the vendor's
                # own (a gateway's 504, issue #759). It says nothing about whether this turn can be
                # finished, and it is the path an outage takes, so it does not count toward the
                # resume ceiling (issue #589): the item waits for the cause to clear.
                self.claims.recount(
                    self.timeline_uuid, uuid, kind=kind, resumes=claim.resumes, reason=claim.reason
                )
                # An outage the router is about to try again is not yet a failure (issue #957), so
                # its traceback rides a WARNING; anything else, and the last attempt, keep ERROR.
                _log.log(
                    logging.WARNING
                    if is_outage(exc) and another_attempt_follows()
                    else logging.ERROR,
                    "Resuming the interrupted turn failed (%s, not a fault of the turn, so not "
                    "counted toward the resume ceiling); the next wake will try again.",
                    type(exc).__name__,
                    exc_info=True,
                )
                self._log_deferred(kind, uuid, reason="resume_failed")
                self._note_outage(kind, uuid, exc)
                disposition = _PENDING
            elif attempt < RESUME_CEILING:
                # It timed out — twice over, since the in-wake retry already doubled its budget.
                # That is this turn being too much to finish in time, and it counts; the reason
                # rides the claim, as written, in case the next wake has to post the note.
                self.claims.recount(
                    self.timeline_uuid, uuid, kind=kind, resumes=attempt, reason=stall_detail(exc)
                )
                _log.exception(
                    "Resuming the interrupted turn timed out (resume %d of %d); the next wake will "
                    "try again.",
                    attempt,
                    RESUME_CEILING,
                )
                self._log_deferred(kind, uuid, reason="resume_failed")
                # A fault of the turn, never an outage (#589), so it earns no patient retry: the
                # router re-waking it within minutes would spend the ceiling on a slow vendor.
                self._outage_items.pop((kind, uuid), None)
                disposition = _PENDING
            else:
                # The last resume the ceiling allows, and it timed out too (issue #589). Replaying it
                # again would send the same — now larger — context into the same failure, wake
                # after wake. Stop, and say so where the peer will see it.
                _log.exception(
                    "Resuming the interrupted turn timed out (resume %d of %d); stalling it.",
                    attempt,
                    RESUME_CEILING,
                )
                disposition = self._stall(
                    session,
                    item,
                    turn,
                    kind=kind,
                    text=text,
                    resumes=attempt,
                    detail=stall_detail(exc),
                )
                self._resumed.append((turn, _STALLED if disposition == _FINAL else disposition))
                return disposition
        self._resumed.append((turn, disposition))
        return disposition

    def _stall(
        self,
        session: Session,
        item: object,
        turn: Message,
        *,
        kind: str,
        text,
        resumes: int,
        detail: str,
        mine: bool = True,
    ) -> str:
        """Stop resuming an item that cannot be finished — post a stall note, and mark it (#589).

        The ruling: *a bad ask should cost one wasted wake and a visible stall, never a crash loop.*
        So the note goes to the timeline, **in the harness's own words** (`_report.stall_body`):
        what was being worked on, that it could not finish, what would help. It is the
        provider-failure report's case reached by repetition — the model cannot get this done, so
        there is no agent to ask — and it is mechanical, with no model anywhere in it, because the
        model is the thing that keeps failing.

        Then the item is **abandoned** — settled, so the record passes it and nothing stalls
        behind it — and a WARNING says so (``wake stalled``). The caller must already own the
        claim. Four properties hold it together:

        - **The note is posted first, and only a posted note licenses the abandon.** A platform
          that refuses the post (``_post`` returns ``None`` and logs its ERROR) leaves the item in
          flight with its count at the ceiling and `detail` on the claim, so the next wake stalls it
          again *without* a model call and says the same thing. An abandon with no note would be a
          silent drop, which is the one outcome worse than the loop.
        - **The note is keyed on the turn**, not the item (`_idempotency.STALL_NOTE`, anchored like
          every other key the turn mints, `_anchor_of`), so a wake that dies after posting it costs
          nothing — whichever of the turn's messages the next wake stalls it through, the platform
          returns the same note.
        - **The batch is settled before the item that owns the resume.** That item's claim carries
          the count; its batch-mates' do not. Abandoned first, it would leave a mate that a wake
          dying here hands to the next one as a fresh orphan — resumed again, after the note said
          nothing more would happen. Settled last, it keeps the count until the mates are done.
        - **The peer's half is still mined** — their message is real whatever happened to ours
          (`_observe`'s own rule) — and the harness's note never is.
        """
        uuid = item.content.uuid
        work = _turn_work(session.history, turn)
        tool_calls = sum(len(message.tool_calls) for message in work)
        described = self._report_item_desc(item, kind)
        if kind == _MESSAGES and len(turn.items) > 1:
            described = f"your last {len(turn.items)} messages"
        body = stall_body(item=described, resumes=resumes, tool_calls=tool_calls, detail=detail)
        note = self._post(
            body,
            kind="stall-note",
            idempotency_key=mint_key(
                timeline=self.timeline_uuid,
                anchor=_anchor_of(turn, item),
                kind=STALL_NOTE,
                ordinal=1,
            ),
        )
        if note is None:
            self.claims.recount(self.timeline_uuid, uuid, kind=kind, resumes=resumes, reason=detail)
            # The ceiling reached and the note refused: the item stays in flight with the words on
            # its claim, for a wake nothing is scheduled to start (issue #596) — say so, greppably.
            self._log_deferred(kind, uuid, reason="stall_note_refused")
            return _PENDING
        if mine:
            rendered = turn.content or text(item)
            dialogue, withheld = _turn_filed(turn, item, kind, rendered)
            self._observe(
                dialogue,
                "",
                withheld=withheld,
                item=_turn_item(turn, item, kind),
                task_instructions=_instructions_of(item, kind),
                kind=kind,
            )
        for mate in turn.items:
            if mate != uuid:
                self._stall_mate(mate, kind)
        reason = f"stalled after {resumes} failed resume(s): {detail}"
        self.claims.abandon(self.timeline_uuid, uuid, kind=kind, reason=reason)
        _log.warning(
            "%s %s",
            head("wake stalled", YELLOW),
            kv(
                item=uuid,
                kind=kind,
                timeline=self.timeline_uuid,
                handle=_handle_of(item),
                resumes=resumes,
                tool_calls=tool_calls,
                note=_uuid_of(note),
                reason="resume_ceiling",
                detail=reason,
            ),
        )
        return _FINAL

    def _stall_mate(self, uuid: str, kind: str, claim: Claim | None = None) -> bool:
        """Abandon one batch-mate of a stalled turn — taken over first, never from a live wake.

        The stall note spoke for the whole batch, so resuming the turn again for this message is the
        loop the ceiling just broke. The take-over is the same compare-and-swap every recovery
        verdict uses: a mate still held by a live wake is left to it (that wake is resuming the same
        turn through it, and will reach its own verdict). ``False`` when it was not ours to settle.
        """
        claim = claim or self.claims.read(self.timeline_uuid, uuid, kind=kind)
        if claim is None or claim.settled:
            return claim is not None
        claim = self.claims.effective_owner(self.timeline_uuid, uuid, kind=kind, claim=claim)
        if not self.claims.orphaned(claim) or not self.claims.reclaim(
            self.timeline_uuid, uuid, kind=kind, owner=claim.wake
        ):
            return False
        reason = "stalled with the turn that carried it"
        self.claims.abandon(self.timeline_uuid, uuid, kind=kind, reason=reason)
        _log.warning(
            "%s %s",
            head("wake stalled", YELLOW),
            kv(item=uuid, kind=kind, timeline=self.timeline_uuid, reason="batch_mate"),
        )
        return True

    def _as_resumed(self, item: object, claim: Claim, kind: str, outcome: str) -> str:
        """Settle a batch-mate of a turn this wake has already resumed, the way that resume went.

        Finished → commit it. Stalled → abandon it with the turn (issue #589) — normally `_stall`
        has already done so and this is never reached, but a mate it could not take over then may
        be orphaned now. Anything else → it stays pending, as its turn did.
        """
        if outcome == _FINAL:
            return self._committed(item, kind)
        if outcome == _STALLED:
            return _FINAL if self._stall_mate(item.content.uuid, kind, claim) else _PENDING
        return _PENDING

    def _resumed_outcome(self, turn: Message) -> str | None:
        """How this wake's resume of `turn` went, or ``None`` if it has not resumed it.

        Keyed by **identity**, not equality: two turns carrying the same text are `==`, and
        resuming the wrong one twice is a second post the keys do not dedupe.
        """
        for resumed, outcome in self._resumed:
            if resumed is turn:
                return outcome
        return None

    def _resumed_carrying(self, item: object) -> str | None:
        """How this wake's resume of the turn carrying `item` went — by **uuid**, not by identity.

        `_resumed_outcome` answers the same question about a turn we still have in hand, and it is
        the right test *while the turn is in the transcript*. This is the one that survives the turn
        leaving it: a resume ends in a compaction, and a compaction can drop the turn it just
        finished (it is not necessarily the newest, which is the only one the cut protects). After
        that the turn object still exists — we are holding it, in `_resumed` — but `_turn_of` can no
        longer find it in `history`, so every other message of that batch would classify as evidence
        that is *gone* rather than work that is *done*.

        A legacy turn carries no uuids, so this finds nothing and the identity test still backs it up
        inside the tool-call branch.
        """
        uuid = _uuid_of(item)
        if uuid is None:
            return None
        for resumed, outcome in self._resumed:
            if uuid in resumed.items:
                return outcome
        return None

    def _reissue_interrupted_creates(self, session: Session, turn: Message) -> None:
        """Re-run each interrupted **platform create** under the key its dead wake minted for it.

        The one class of interrupted call that can be safely re-executed, because the platform
        recognizes the key and returns the original record rather than making a second one. The
        ordinal comes from `_idempotency.creates` — the *same* walk the live mint counts off, so the
        two cannot disagree, and disagreeing would mean minting a key the platform has never seen
        and posting the message twice.

        Everything else keeps its "outcome unknown" result. A failure here is fed back to the model
        as the tool's result, exactly as a live tool failure is: the turn continues either way.
        """
        # Name the turn *before* anything mints: the minter counts its ordinal off this turn's work,
        # and an unnamed turn reads as no work at all — every create in it minting ordinal 1.
        session.working_on(turn)
        for create in interrupted(_turn_work(session.history, turn), INTERRUPTED):
            with self.keys.reissue(create.kind, create.ordinal):
                text = self.harness.engine.run_tool(create.call.name, create.call.arguments)
            assert create.result is not None  # `interrupted` only yields calls that have one
            create.result.content = text
            _log.warning(
                "re-issued %s",
                kv(
                    tool=create.call.name,
                    kind=create.kind,
                    ordinal=create.ordinal,
                    timeline=self.timeline_uuid,
                ),
            )
        session.persist()

    def _abandon(self, item: object, claim: Claim, kind: str, why: str, detail: str) -> str:
        """Take an orphan over in order to **drop** it — the at-most-once trade, made deliberately.

        The compare-and-swap is not ceremony: a rival wake could be recovering this same orphan and
        reaching a *different* verdict (its transcript is the same, but it may have won a resume we
        lost). Losing the take-over means someone else owns the decision, so we step aside rather
        than abandoning an item another wake is mid-way through answering.
        """
        uuid = item.content.uuid
        if not self.claims.reclaim(self.timeline_uuid, uuid, kind=kind, owner=claim.wake):
            return _PENDING
        return self._drop(item, kind, why, detail)

    def _drop(self, item: object, kind: str, why: str, detail: str) -> str:
        """Abandon this item, and say so at ERROR — **a drop is never silent, for any kind.**

        The residual at-most-once case, reached from exactly two places (a resume that cannot fit in
        the model's context window; a turn a compaction destroyed). `abandoned` is a *settled* phase,
        so the record may pass the item and nothing stalls behind it: a loud drop, never a silent
        pin. The caller must already own the claim. `why` is the line's slug (``compacted_away``,
        ``context_length``, ``payload_too_large``); `detail` is the sentence, kept on the line beside
        it and as the claim's own abandon reason, which is not a log field (issue #759).
        """
        uuid = item.content.uuid
        self.claims.abandon(self.timeline_uuid, uuid, kind=kind, reason=detail)
        _log.error(
            "dropped %s",
            kv(
                item=uuid,
                kind=kind,
                timeline=self.timeline_uuid,
                handle=_handle_of(item),
                reason=why,
                detail=detail,
            ),
        )
        return _FINAL

    def _redrive(self, item: object, claim: Claim, why: str, kind: str) -> str:
        """Take over an orphaned claim so this wake acts on the item. `_PENDING` if we lose it.

        The take-over is a compare-and-swap against the **owner we judged orphaned** (`claim.wake`),
        so a wake that lost the race — because a rival recovered it first, or because the "dead"
        owner was not the one still holding it — steps aside instead of acting in parallel.
        """
        uuid = item.content.uuid
        if not self.claims.reclaim(self.timeline_uuid, uuid, kind=kind, owner=claim.wake):
            return _PENDING  # another recovering wake won the take-over; let it answer
        _log.warning(
            "re-driving %s",
            kv(
                item=uuid,
                kind=kind,
                timeline=self.timeline_uuid,
                handle=_handle_of(item),
                reason=why,
            ),
        )
        return _OURS

    def _committed(self, item: object, kind: str) -> str:
        """The dead wake's turn **finished**. Commit its claim; there is nothing else to do.

        This is the Unspoken Channel's payoff in the recovery path (issue #293). The predecessor of
        this method held a saved reply and had to get it onto the timeline exactly once — which
        meant asking the platform whether it was already there, which meant comparing message
        bodies byte for byte, which meant a residual (small, real) false-match between two
        coincidentally identical replies, and a re-post path that could double-speak if the
        platform ever normalized a body.

        None of that survives the inversion, because the premise it rested on is gone: **the
        harness no longer holds a reply, because the harness no longer posts one.** A turn that
        reached its terminal narration is a turn the model finished — every message it decided to
        send, it sent itself, mid-turn, through its tools, and the platform has them. Every message
        it decided *not* to send is a decision, not a dropped write. So "did the reply land?" is not
        a question with an answer to hunt for; it is not a question at all.

        **A turn that settled on text having called no tools is a turn that chose silence**, and
        that is a decision too — including the rare one a mid-generation rebuild was about to
        replace (`_generate_settled` rolls a stale, speechless build back; a wake killed in the
        window between writing it and unmaking it leaves it standing). Committing it is right: the
        agent read the message and answered it with silence, and the newer message that triggered
        the rebuild drives its own turn, with this whole exchange in front of the model. What must
        never happen is the *reverse* — treating it as unfinished and running it again.
        """
        uuid = item.content.uuid
        _log.info(
            "recovered %s",
            kv(
                item=uuid,
                kind=kind,
                timeline=self.timeline_uuid,
                handle=_handle_of(item),
                action="turn-completed",
            ),
        )
        self.claims.commit(self.timeline_uuid, uuid, kind=kind)
        return _FINAL

    def _forget_settled(self, session: Session) -> None:
        """Drop every uuid a compaction summary is holding whose item's fate is now decided.

        **This is what bounds the one thing issue #289 adds to the transcript.** A summary inherits
        the uuids of the turns it destroyed (`_context._carried_items`) so the recovery can tell "the
        model never saw this" from "the model saw it and the evidence is gone". Left alone, that list
        would accumulate one uuid per item ever handled on the timeline, forever — which is precisely
        the unbounded-content defect Context Discipline exists to forbid, even though these uuids cost
        no tokens (`items` is persisted and never sent to a provider; the cost is disk and parse).

        A uuid is evidence only while its item's disposition is *undecided* — the recovery reads it
        only for an item whose claim is still `in-flight`. So once the claim reaches a final phase,
        the uuid has no reader left, and it goes. In steady state that empties the list within a wake
        or two of the compaction that filled it, leaving the handful of items genuinely in flight.

        A uuid with **no claim in any kind** is not evidence either and is dropped: the recovery only
        ever asks about claimed items (`_recover` skips a claim of ``None``), so nothing can come
        looking for it.

        **This mutates `history` in place, which the persistence caps deliberately do not** — so the
        difference is worth naming rather than leaving as an apparent inconsistency. Those cap the
        payloads a *turn* is producing, and a save can land **mid-turn**, while the engine is still
        holding the very list they would reach into (Context Discipline). This runs after all four
        reconciles have returned: no turn is in flight, nothing is holding the list, and what it
        edits is a summary's `items` — which the model never reads, because `items` is persisted and
        never sent to a provider. Moving it inside a turn would make it exactly the hazard the caps
        are written to avoid.
        """
        changed = False
        for message in session.history:
            if message.role != "system" or not message.items:
                continue
            keep = [uuid for uuid in message.items if self._undecided(uuid)]
            if len(keep) != len(message.items):
                message.items = keep
                changed = True
        if changed:
            session.persist()

    def _undecided(self, uuid: str) -> bool:
        """Is this item still awaiting a disposition, in any kind? (i.e. is it still evidence?)

        The kinds are searched rather than known because a summary carries bare uuids — the one
        thing a turn records about the items it was answering. An item is claimed in exactly one
        kind, so the first claim found is the answer.
        """
        for kind in (_MESSAGES, _ASSETS, _EVENTS, _TASKS):
            claim = self.claims.read(self.timeline_uuid, uuid, kind=kind)
            if claim is not None:
                return not claim.settled
        return False  # never claimed → nothing will ever come looking for it

    def _settle(self, kind: str) -> None:
        """Commit this wake's claims, then advance this kind's record — **the only place it moves.**

        Two steps, in this order, and the order is the guarantee:

        1. **Commit every item of this kind this wake owns.** Until now they were `in-flight`; a
           crash before this point leaves them that way, which is precisely what lets the next wake
           recover them rather than lose them.
        2. **Advance the record — but never past an item whose fate is undecided.** What "the
           record" is depends on the kind, and so does what "past" means. Both rules refuse to pass
           an unsettled item; they differ only because a cursor and a set fail differently.

        **A mark-backed kind (messages, assets, webhook deliveries) is a *cursor*.** `_messages_since`
        walks newest-first and stops at it, so passing an item hides it from every future wake.
        Everything this wake handled is final by now, but an item owned by a *concurrent* wake
        (`_PENDING`) is not: if that wake then died, a mark past it would re-create the exact bug
        this fixes. So the mark stops at the newest item with an unbroken run of settled items
        behind it, and a foreign item simply holds it back until its owner settles it — after which
        a later wake sails past both. It converges, and the re-read it costs in the meantime is a
        timeline read, not a model call.

        **A seen-backed kind (tasks) is a *set*, so an undecided task holds back only itself.**
        There is no cursor to pin: the queue is the platform's `activated` list (`_wake_tasks`), and
        a task simply stays on it until this agent records it. So each settled task is recorded on
        its own, and an unsettled one is left off the set — which re-offers exactly that task on the
        next wake, and nothing else. Applying the cursor rule here would be strictly worse: one task
        a concurrent wake happened to hold would suppress the record of every task behind it, and
        those would then be re-driven — turns re-run, tools re-fired — for no reason at all.
        """
        ledger = self._ledger[kind]
        for uuid, disposition in ledger:
            if disposition == _OURS:
                self.claims.commit(self.timeline_uuid, uuid, kind=kind)
        if kind in _SEEN_KINDS:
            for uuid, disposition in ledger:
                if disposition != _PENDING:
                    self.seen.add(self.timeline_uuid, uuid, kind=kind)
            return
        newest = None
        for uuid, disposition in ledger:
            if disposition == _PENDING:
                break  # a live wake still owns this one; the mark may not pass it
            newest = uuid
        if newest is not None:
            self.marks.set(self.timeline_uuid, newest, kind=kind)

    def _absorb_after_hold(self, batch: list[object]) -> None:
        """Fold into `batch` the messages that landed while the breaker held this wake (issue #592).

        Only the *read* may degrade: a platform that will not answer after
        the hold leaves the batch as it was, and nothing is lost by answering what is in hand —
        the router queued a delivery for every message that landed, and the next wake reads past
        the mark. The fold itself is never guarded, because `_absorb` claims as it goes, and a
        half-finished fold swallowed as though it were none would leave claimed messages out of the
        turn that is about to commit them.
        """
        try:
            fresh = self._fetch_fresh()
        except Exception:  # noqa: BLE001 - the fold is an economy; it must never break the wake
            _log.warning(
                "Could not re-read timeline %s after the breaker hold; answering the batch in hand.",
                self.timeline_uuid,
                exc_info=True,
            )
            return
        batch.extend(self._absorb(fresh))

    def _pace_and_settle(self, batch: list[object]) -> None:
        """Loop 1 — read-pace the newest peer AI message, settling if a newer one lands mid-read.

        Simulate a human reading the newest peer *AI* message before replying, so an AI↔AI
        exchange is watchable and stays under the wake-breaker's trip line. Then re-read: if a
        newer peer message arrived *during* the sleep, fold it into the batch; if that newest
        arrival is itself a peer AI, restart the wait on it (a settling loop) — otherwise break
        (a human arrival means "respond now"). This is what stops the pre-#226 doublet: the
        reply reacts to the settled newest, not a snapshot taken before the sleep.

        Skipped entirely — an instant reply, exactly as before — when: pacing is disabled (the
        kill switch); or the newest peer message is a **human** (the
        ``kind == "ai"`` gate is the whole opt-in). New peer messages folded in here are marked
        and claimed by `_absorb`, so they are answered by this wake, not dropped.

        **Bounded by `max_builds` restarts.** In a 1-on-1 the settle converges in a step or two
        (the peer waits for this agent's reply). But with 3+ AI peers — or a peer whose own pacing
        is disabled — a new peer-AI message can land during *every* read window, so an uncapped
        settle would hold the wake (and the router's per-agent lock) indefinitely. The restart
        count is capped at `max_builds` (the same worst-case bound Loop 2 uses); once hit, the
        wake stops settling and proceeds to generate against the batch it has, folding any later
        arrivals through Loop 2 instead (and the rest drive the next wake). A WARNING is logged so
        a genuinely runaway timeline is visible.

        **Never crash the wake over pacing (B2) — and never swallow the fold.** A bad `created_at`
        or any hiccup in the pacer, or a re-read the platform will not answer, degrades to *no
        further delay* and proceeds with the batch in hand — the same invariant the
        brief/dashboard/memory hooks are held to, and nothing is lost by it: a message this read
        missed has a delivery of its own. `_absorb` is the one step that is **not** guarded,
        because it claims as it goes. A fold that failed half-way has already claimed and ledgered
        the messages before the failure, and swallowing the error would drop them from the batch
        while leaving them `_OURS` — so `_settle` would commit messages the model never saw. It
        propagates instead: the claims stay in flight, the mark holds, and the next wake re-drives
        them. (Loop 2's fold was never guarded; this one was, until it was found reviewing #592.)
        """
        if not self.pacer.enabled:
            return
        newest = batch[-1]
        if getattr(newest.user, "kind", None) != "ai":
            return  # a human (or non-AI) newest → respond now, no read-pace
        restarts = 0
        while True:
            try:
                self.pacer.pace(newest)
                self.claims.beat()  # the batch is claimed and a read can take minutes (issue #532)
                fresh = self._fetch_fresh()
            except Exception:  # noqa: BLE001 - pacing must never break the wake; degrade to no delay
                _log.warning("Read-pacing failed; answering without further delay.", exc_info=True)
                return
            new_peers = self._absorb(fresh)
            batch.extend(new_peers)
            if not (new_peers and getattr(new_peers[-1].user, "kind", None) == "ai"):
                return  # settled: the newest is stable (or the latest arrival is a human)
            restarts += 1
            if restarts >= self.max_builds:
                _log.warning(
                    "Read-pace settle hit the %d-restart cap for timeline %s (a runaway "
                    "multi-peer timeline?); proceeding to generate against the current batch.",
                    self.max_builds,
                    self.timeline_uuid,
                )
                return
            newest = new_peers[-1]  # a newer peer AI landed: restart the read on it

    def _generate_settled(
        self,
        session: Session,
        batch: list[object],
        backlog: Sequence[object] = (),
    ) -> str:
        """Loop 2 — run the turn against the batch, rebuilding if a message lands mid-generation.

        Optimistic concurrency (compare-and-swap) around the model call: generate against the
        batch snapshot, then re-read; if a peer message (human *or* AI — all senders count) has
        arrived *since* the batch's newest, fold it in and regenerate, up to `max_builds` times.
        The `max_builds`-th build stands **unconditionally** (no staleness check after it);
        messages that land during that final build are left **unseen** — not marked or claimed —
        so they drive the *next* wake rather than being lost.

        Returns the turn's **unspoken narration** — never a reply to post (issue #293).

        **A build that ran tools is never rolled back, and that is what keeps the agent from
        speaking twice.** The rollback (`del session.history[...]`) erases the transcript, not the
        world: a tool call's effects are real and irreversible — an image generated, a task
        scheduled, and now, most importantly, **a message posted**. Since speech is a tool call,
        rebuilding a build that spoke would say it again. So a build whose transcript span contains
        any tool turn is **committed**: it stands as-is and never rebuilds. Only a pure-text build —
        an agent that has said nothing yet — is eligible for a compare-and-swap rebuild, and it is
        free to rebuild precisely *because* it has said nothing. The guard predates the inversion
        (it was written for images) and inherits its most important job from it.

        The brief rides ephemerally with every build (composed once — see `_wake_brief`), so it
        never lands in the transcript and never needs rolling back. Its recall ranks against the
        whole batch as it stands before the first build and, on a first wake, the seeded
        ``backlog`` (`_recall_query`, issue #744). Intermediate (stale) pure-text
        builds *are* rolled back out of the transcript so only the surviving turn persists. Loop 2
        does **not** re-pace — Loop 1 already simulated the read, and re-pacing could stall a reply
        indefinitely in a chatty timeline. With pacing disabled it collapses to a single build (the
        pre-#226 single-shot behavior).
        """
        brief = self._wake_brief(query=_recall_query(batch, backlog))
        base_len = len(session.history)  # rollback point: before any build
        # The anchor every key this turn mints is derived from: the batch's **oldest** message, and
        # oldest because it is the one thing a rebuild cannot change (a rebuild only ever appends
        # newer messages). Fixed here, before the first build, so every build of this turn — and
        # any later wake that has to finish it — mints the same keys.
        anchor = _uuid_of(batch[0])
        builds = 0
        while True:
            rendered = self._shown(batch)
            # Re-arm per build, not per wake: a rebuild reads a *different* batch (a message landed
            # mid-generation), so "was this addressed to me, and have I acted?" has to be re-asked of
            # the text the model is actually about to read. Arming also resets the one-shot nudge, so
            # a rolled-back build's nudge does not silence the informer on the build that replaces it.
            #
            # This is the message path, so it passes `counterpart_message` — the one-on-one arm's
            # gate (issue #332). `_absorb` self-filters the agent's own posts, so the batch is peer
            # messages by construction; the check is written honestly anyway rather than resting on
            # that distant invariant, and on a two-viewer timeline it is what turns a plain 1-on-1
            # message with no @handle into a guaranteed second chance (the @briggs incident).
            self.informer.arm(
                rendered,
                counterpart_message=any(not self._is_own(m) for m in batch),
            )
            narration = self._send_batch(session, rendered, brief, batch, anchor)
            builds += 1
            # **A compaction during the build invalidates `base_len`, so the build is committed.**
            # `Session.send` may compact (`_compact_if_needed`, and the over-length rescue), and a
            # compaction rewrites `history` *in place and shorter* — after which `base_len` no
            # longer points at this build's start, and both lines below quietly lie:
            # `history[base_len:]` comes back **empty**, so `used_tools` reads False even when the
            # build ran tools, and `del history[base_len:]` becomes a **no-op**, so the "rolled
            # back" build is still in the transcript when the next one is appended. Together they
            # rebuild a tool-using turn and **re-fire its side effects** — a second image generated
            # and posted for one request, or the same answer said twice — which is the one thing
            # this loop promises never to do. There is no index into a list that a rewrite of that
            # list preserves, so the honest move is not to compute a cleverer index: it is to stop
            # rebuilding. The build stands as-is (never rolled back, never re-run), and anything
            # that landed during it simply drives the next wake, exactly as `max_builds` already does.
            compacted = len(session.history) < base_len
            # A build that engaged tools has committed irreversible side effects — including,
            # since #293, anything it *said*. Standing on it (never rebuilding) is the only safe
            # move: a rollback+rebuild would re-fire them.
            used_tools = any(turn.role == "tool" for turn in session.history[base_len:])
            if not self.pacer.enabled or builds >= self.max_builds or used_tools or compacted:
                return narration  # pacing off → one build; the cap, tools, or a compaction → stand
            # Absorb the fresh read regardless — this marks any self post. Only peer messages fold
            # in and trigger a rebuild.
            new_peers = self._absorb(self._fetch_fresh())
            if not new_peers:
                return narration  # snapshot still current (any self post just handled) — stand
            # Stale: a peer message landed during generation. Fold it in, roll the stale build out
            # of the transcript, and regenerate against the current batch. Safe precisely because
            # this build ran no tools: it has said nothing, so there is nothing to unsay.
            #
            # The rollback **rewrites the file**, and since #297 it has to: the build being
            # discarded is already on disk, so an in-memory-only `del` would leave it there for a
            # wake killed before the replacement build persisted.
            batch.extend(new_peers)
            session.rollback(base_len)

    def _send_batch(
        self,
        session: Session,
        text: str,
        brief: str | None,
        batch: list[object],
        anchor: str | None,
    ) -> str:
        """Send the batch as one user turn, degrading the engine's step-cap to a graceful note.

        The batch counterpart of `_engage`'s model call; Loop 2 composes the brief once and passes
        it down, so a rebuild re-shows the same brief rather than re-composing (and re-fetching the
        live dashboard) per build. Messages carry no images, so this is text-only. `EngineError`
        (the `max_steps` cap) degrades to a short, honest note; other failures
        propagate to the entrypoint, which reports them cleanly.

        The turn is stamped with the **uuids it carries** and the minter is armed on the batch's
        anchor (issue #297): together they are how a wake that is killed here is recoverable — the
        uuids say which messages the model was shown, and the anchor is what any create in the turn
        keys against, identically on the wake that dies and the wake that finishes it.
        """
        self._degraded = False
        items = [uuid for uuid in (_uuid_of(message) for message in batch) if uuid is not None]
        # Kept on the turn only when it differs from what is shown: a wake that finishes this turn
        # later has the transcript, and may no longer have the batch or its handling (issue #1118).
        dialogue, withheld = self._filed(batch)
        if anchor is not None:
            self.keys.begin(session, timeline=self.timeline_uuid, anchor=anchor)
        else:
            self.keys.clear()  # nothing to anchor on — see `_engage`; never key to a stale anchor
        try:
            narration = session.send(
                text,
                brief=brief,
                brief_sections=self._brief_sections,
                items=items,
                dialogue=dialogue if withheld else None,
            )
        except EngineError as error:
            narration = self._stuck_note(error)
        self._model_ok()  # a call got through → clear any billing-blocked marker (issue #336)
        return narration

    def _stuck_note(self, error: EngineError) -> str:
        """The canned narration for a degraded turn — and the WARNING that says one happened.

        `EngineError` reaches a wake only as the fallback-of-the-fallback: the step budget was
        spent *and* the engine's reserve summary (the self-authored progress report) failed or
        came back empty. The note is now **unspoken** like every other turn ending (issue #293):
        it goes to the journal and to the agent's own next turn, not to a peer — which is the
        honest destination for "the harness gave up on this turn", a fact about the machinery
        rather than an answer to anybody. To the operator this once looked like a perfectly
        ordinary wake, so the degradation is logged at WARNING, carrying the engine's own reason,
        wherever a wake catches it.
        """
        self._degraded = True  # labels this turn's unspoken text `kind=stuck`
        _log.warning(
            "%s %s",
            head("degraded", YELLOW),
            kv(timeline=self.timeline_uuid, reason=error.reason, detail=str(error)),
        )
        return _STUCK_NOTE

    def _report_provider_failure(
        self,
        exc: ProviderError,
        *,
        kind: str,
        item_desc: str,
        log_item: str | None,
        posted: list[object] | None,
    ) -> str:
        """Report a permanent / billing provider failure to the timeline — **model-free** (issue #336).

        The model is the thing that just failed, so the harness posts the notice itself, mechanically,
        through the SDK under the agent's identity (`_post`, which costs no vendor credit). The
        vendor error rides inside **verbatim** (decision 3), unless it carries a credential held
        (`_report._postable`). This is the sanctioned
        Unspoken-Channel exception: the model cannot be reached to speak, which is the one case that
        invariant could not cover (see `_report`).

        Returns the item's disposition, and the two classes diverge exactly here:

        - **Permanent** → `_FINAL`. The report *is* the item's handling; the caller settles the item so
          the mark passes it and it is never re-driven. One notice, always posted.
        - **Billing** → `_PENDING`. The account is out of credit and heals only when a human funds it,
          so the item is left pending and resumes on the first successful call after funding. The
          notice is **debounced** per timeline (one per outage — `BillingState`) and `self._billing_blocked`
          is set so the rest of this wake fails fast instead of hammering an unfunded account.

        `posted` collects the posted notice for the wake's bookend count; ``None`` (the recovery path)
        skips that accounting — the post is still made and still logged by `_post`.
        """
        rc = classify(exc)
        if rc is None:  # pragma: no cover - the catch only ever hands us a reported class
            raise exc
        provider, _ = describe_provider(self.harness.provider)
        body = report_body(rc, item=item_desc, provider=provider, exc=exc)
        if rc.kind == BILLING:
            self._billing_blocked = True
            if self.billing.note_and_check(self.timeline_uuid):
                sent = self._post(body, kind="failure-report")
                if sent is not None and posted is not None:
                    posted.append(sent)
                _log.error(
                    "%s",
                    billing_onset_line(
                        reason=rc.reason,
                        provider=provider,
                        timeline=self.timeline_uuid,
                        delivery=delivery_id(),
                    ),
                )
            else:
                # Already announced this outage on this timeline — stay quiet ("fail fast and quiet"),
                # but leave a greppable breadcrumb so the outage's *duration* is visible in the logs.
                _log.warning(
                    "%s",
                    billing_repeat_line(
                        reason=rc.reason,
                        provider=provider,
                        timeline=self.timeline_uuid,
                        delivery=delivery_id(),
                    ),
                )
            return _PENDING
        sent = self._post(body, kind="failure-report")
        if sent is not None and posted is not None:
            posted.append(sent)
        _log.error(
            "%s %s",
            head("wake reported_failure", RED),
            kv(
                kind=PERMANENT,
                reason=rc.reason,
                provider=provider,
                item=log_item,
                timeline=self.timeline_uuid,
                delivery=delivery_id(),
            ),
        )
        return _FINAL

    def _report_item_desc(self, item: object, kind: str) -> str:
        """A peer-facing name for the item a failure report is about (a filename, or the kind).

        For an asset the filename is what a human recognizes ("the file you shared (photo.jpg)"); the
        other kinds have no natural name, so they read by what they are. Degrades to a bare noun if the
        SDK object is shaped unexpectedly — a report must never crash on the item it is describing.
        """
        if kind == _ASSETS:
            file = getattr(getattr(item, "content", None), "file", None)
            filename = getattr(file, "filename", None)
            return f"the file you shared ({filename})" if filename else "the file you shared"
        if kind == _EVENTS:
            return "the webhook delivery"
        if kind == _TASKS:
            return "the scheduled task"
        return "your message"

    def _settle_stop(self, stop: WakeStopped, session: Session | None) -> str:
        """SIGTERM (issue #798): settle what this wake holds, and return the signal's name.

        The wake was stopped, and a stop is a stop. Whatever it still holds in flight is settled
        here, so no later wake resumes or re-drives it — the session has already ended the running
        turn on `STOPPED_NOTE`. The caller then lets the stop go on out, so the entrypoint dies by
        the signal.
        """
        self._stop_held(stop)
        self._note_stop(session)
        return stop.signal_name

    def _progress(self) -> None:
        """The session's progress hook: beat the claims, and reset the outage debounce (#532, #951).

        The engine calls it after every successful model call (and every tool result), so the
        outage marker clears at **the first successful call**, as the ruling asks — not only when a
        whole turn returns, which a turn whose fourth call fails never does. One `exists()` check a
        step on a healthy wake. Never raises: the session logs a failing hook and carries on.
        """
        self.claims.beat()
        self.outages.recovered(self.timeline_uuid)

    def _note_outage(self, kind: str, uuid: str, exc: BaseException) -> None:
        """Record how a resume left an item pending — on an outage, or not (issue #951).

        Only a temporary fault is an outage (`is_outage`); a platform refusal or a harness fault the
        same ``except`` absorbs is not, and keeps the exit code it had. The **latest** failure of
        the item is what counts, so a later pass that fails it some other way forgets the outage.
        Whether the wake gave up on it is decided as the wake ends (`_outage_left`), once every
        pass has had its chance.
        """
        if isinstance(exc, ProviderError) and is_outage(exc):
            self._outage_items[(kind, uuid)] = exc
        else:
            self._outage_items.pop((kind, uuid), None)

    def _outage_left(self) -> ProviderError | None:
        """The outage a resume left an item waiting on, if that item is still unsettled (issue #951).

        Read off the claims, as `_report_deferred` reads them: an item a later pass finished is not
        one this wake gave up on. The latest such fault, when there are several.
        """
        left = None
        for (kind, uuid), exc in self._outage_items.items():
            claim = self.claims.read(self.timeline_uuid, uuid, kind=kind)
            if claim is None or not claim.settled:
                left = exc
        return left

    def _gave_up(self, exc: ProviderError, posted: list[object]) -> None:
        """This wake is giving up on an outage: record it, and tell the timeline once if last (#951).

        **Model-free**, like every report (`_report`): the model is the thing that cannot be
        reached, so the harness posts the notice itself, in its own words (`outage_body`). Three
        gates, in order:

        - **Only the router's last attempt speaks** (`last_attempt`). An earlier attempt is followed
          by another, which may simply succeed; a notice it posted would announce an outage the
          retry then ends.
        - **Once per outage per timeline** (`OutageState`): a later delivery's last attempt during
          the same outage stays quiet, until a successful call clears the marker.
        - **The marker is written only once the post landed**: a post the platform refused told
          nobody, so the next last attempt tries again (`_post` has already logged `post failed`).

        Never raises: the wake is already ending on a fault, and a failure to tell the timeline about
        it must not replace that fault with another.
        """
        self.gave_up = exc
        try:
            if not last_attempt() or self.outages.noted(self.timeline_uuid):
                return
            provider, _ = describe_provider(self.harness.provider)
            sent = self._post(outage_body(provider=provider, exc=exc), kind="failure-report")
            if sent is None:
                return
            posted.append(sent)
            self.outages.note(self.timeline_uuid, notice=_uuid_of(sent))
            _log.error(
                "%s %s",
                head("wake reported_failure", RED),
                kv(
                    kind=OUTAGE,
                    reason=fault_slug(exc),
                    provider=provider,
                    timeline=self.timeline_uuid,
                    delivery=delivery_id(),
                ),
            )
        except Exception:  # noqa: BLE001 - the wake's own fault must reach the entrypoint intact
            _log.exception("Telling the timeline about the outage failed; the wake ends as it was.")

    def _held_by_notice(self) -> bool:
        """Is this wake owed to nothing but the harness's own outage notice? (issue #957)

        The notice is a new message on the timeline, so its delivery wakes the agent, and before
        this that wake tried the waiting work again, failed on the same outage, exited ``75`` and
        began a second chain of the router's attempts, while the notice said the harness "has
        stopped retrying for now". So a wake on a timeline whose outage was announced, and not yet
        cleared by a successful call (`OutageState`), first asks whether anything has arrived since
        the notice (`_untried_since`). When nothing has, it does no model work at all: no claim, no
        mark, no transcript, nothing settled. What is waiting stays exactly as the notice says, for
        the next wake a new message or a later event starts, and that wake attempts it as any wake
        does.

        **Every fallback attempts the work**, because the error on that side is one more chain and
        the error on the other is a peer's item left unanswered: no marker, a marker with no notice
        uuid (written before #957), or a listing the platform would not give. The check costs a few
        reads, and only while an outage is announced on this timeline.
        """
        notice = self.outages.notice(self.timeline_uuid)
        if notice is None:
            return False
        try:
            untried = self._untried_since(notice)
            if untried is not None:
                kind, uuid = untried
                # Named, so a wake that attempts the work behind a notice says what started it.
                _log.info(
                    "Timeline %s has an outage notice, and %s item %s has not been tried; "
                    "attempting the waiting work.",
                    self.timeline_uuid,
                    kind,
                    uuid,
                )
                return False
        except Exception:  # noqa: BLE001 - a failed check must leave the wake to attempt the work
            _log.warning(
                "Could not tell whether anything arrived on timeline %s since its outage notice; "
                "attempting the waiting work.",
                self.timeline_uuid,
                exc_info=True,
            )
            return False
        _log.info(
            "%s %s",
            head("wake skipped", YELLOW),
            kv(timeline=self.timeline_uuid, delivery=delivery_id(), reason="outage_notice"),
        )
        return True

    def _untried_since(self, notice: str) -> tuple[str, str] | None:
        """A peer's item on this timeline that no wake has tried, as ``(kind, uuid)`` (issue #957).

        ``None`` when there is none. Two tests, and an item that passes either is new:

        - **Above the notice.** The three streams are listed newest-first by UUIDv7
          (`_messages_since`), so an item whose uuid sorts above the notice's was minted after the
          notice was posted.
        - **Unclaimed, and above what the wake that gave up read.** That wake claimed what it acted
          on, and the notice says that is kept. A peer's item below the notice with no claim, and
          above the newest item any wake claimed in its stream, was never tried by anything: one
          that landed while the last attempt sat in its retries, after it had read the timeline.
          Holding it would leave a peer's message unanswered behind a notice it arrived before, so
          it is new. An unclaimed item *below* a claimed one is not: the wake that claimed the
          newer item read past it, and left it as context (the first wake on a timeline answers
          the newest message only and seeds the older ones, `_bootstrap_split`). Counting those
          was the canary's miss on the first release of this hold: on a timeline where nothing had
          settled yet, so no mark, the older message the dead wake had seeded read as new, and the
          notice's own delivery re-drove the claimed one into a second chain.

        Each stream is read down to its mark (everything at or below the mark is settled); a stream
        with no mark yet is read over the bootstrap's window (`context_messages`). A stream in
        which no listed item is claimed has no read point, so an unclaimed peer item there is new:
        the wake that gave up may never have reached that stream.

        The agent's own posts never count, the notice among them. A task is not a stream (one
        scheduled earlier can activate later), so only the claim applies to it, against the
        seen-set. Every miss falls on the side of attempting: an item the wake that gave up never
        reached (it raised on an earlier kind) is unclaimed, reads as new, and costs at worst the
        chain this guards against, never an item. A later attempt of another delivery that began
        before the notice finds its own item claimed and holds: that item is what the notice says
        is waiting. A held item is never dropped, only left for the next wake a peer starts.

        The stated residual, as for the mark (`MarkStore`): a uuid is minted before its record is
        committed, so an item minted a moment before the notice and committed after it, and claimed
        by nothing, still reads as new; and one minted before an item the wake that gave up claimed
        but committed after that wake read the timeline is held, as context would be, until the
        next wake a peer starts lists it above the mark.
        """
        floor = _as_uuid(notice)
        streams = (
            (_MESSAGES, self.client.messages.filter(timeline=self.timeline_uuid), self._is_own),
            (_ASSETS, self.client.assets.filter(timeline=self.timeline_uuid), self._is_own),
            (_EVENTS, self.client.webhook_events.filter(timeline=self.timeline_uuid), None),
        )
        for kind, listing, own in streams:
            mark = self.marks.get(self.timeline_uuid, kind=kind)
            waiting = (
                _recent(listing, self.context_messages)
                if mark is None
                else _messages_since(listing, mark)
            )
            peers = [item for item in waiting if own is None or not own(item)]
            claimed = {
                item.content.uuid
                for item in peers
                if self.claims.read(self.timeline_uuid, item.content.uuid, kind=kind) is not None
            }
            read = max(
                (position for uuid in claimed if (position := _as_uuid(uuid)) is not None),
                default=None,
            )
            for item in peers:
                uuid = item.content.uuid
                position = _as_uuid(uuid)
                if floor is not None and (position is None or position > floor):
                    return kind, uuid
                if uuid in claimed:
                    continue
                if read is None or position is None or position > read:
                    return kind, uuid
        activated = self.client.tasks.filter(timeline=self.timeline_uuid, status="activated")
        seen = self.seen.all(self.timeline_uuid, kind=_TASKS)
        for task in activated:
            uuid = task.content.uuid
            if uuid not in seen and self.claims.read(self.timeline_uuid, uuid, kind=_TASKS) is None:
                return _TASKS, uuid
        return None

    def _model_ok(self) -> None:
        """Self-heal after a successful model call: clear the billing and outage markers (#336, #951).

        A call got through, so the account is funded and the vendor is answering again — the next
        outage should be told from a clean slate. Costs a healthy wake nothing but two `exists()`
        checks; only a genuine billing recovery logs a line.
        """
        if self.billing.recovered(self.timeline_uuid):
            _log.info(
                "%s %s",
                head("wake billing_recovered", GREEN),
                kv(timeline=self.timeline_uuid, delivery=delivery_id()),
            )
        # Success resets the outage debounce too (issue #951), so the next outage is told again.
        # Silent: the notice was the outage's one line, and the recovery is this call's own `llm`.
        self.outages.recovered(self.timeline_uuid)


def _handle_of(item: object) -> str | None:
    """The speaker's handle, for a log line or a note. ``None`` when the object carries none."""
    return getattr(getattr(item, "user", None), "handle", None)


def _evidence_lost(history: list[Message], item: object) -> bool:
    """Did a **compaction** destroy the turn that carried this item? (issue #289)

    The classifier's licence to re-drive is *no turn ⟹ the model never saw it*, and compaction is
    the one thing that can falsify it: it replaces a whole region of `history` with a single summary,
    so a turn that ran tools can simply cease to exist. The summary inherits the uuids of the turns
    it dropped (`_context._carried_items`), which turns an unanswerable question into an answered
    one — *this item was seen, and what its turn did is now unknowable* — and that is a drop we make
    on purpose and loudly, rather than a duplicate we cause by accident.

    A summary is the only `system` turn that ever carries `items`, so the role test is exact.
    """
    uuid = _uuid_of(item)
    if uuid is None:
        return False
    return any(message.role == "system" and uuid in message.items for message in history)


#: The creates that are a *visible timeline action* — the ones the speech ledger counts and the
#: no-reply informer is asking about. A webhook endpoint is a create, but not something a peer sees.
_TIMELINE_ACTIONS = frozenset({MESSAGE, ASSET, TASK})


def _turn_stopped(work: list[Message]) -> bool:
    """Did this turn's work end on the stop note — was its wake stopped, not crashed? (#798)

    Exact match on the harness's own constant, on a `system` turn — the role only the harness
    writes — so nothing a peer or the model says can make a crashed turn read as stopped.
    """
    return bool(work) and work[-1].role == "system" and work[-1].content == STOPPED_NOTE


def _turn_timed_out(exc: BaseException) -> bool:
    """Whether a failed resume ran out of **the budget the harness fitted to it** (issue #589).

    That is the one timeout that says something about the turn: its in-wake retry already doubled
    the budget and it still ran out, so the turn is too much to finish in time, and it counts toward
    the resume ceiling. A deadline that was the vendor's own — a gateway's 504, which is a timeout on
    every vendor (issue #759) — is not: doubling the harness's budget does not move it, and a
    vendor's gateway timing out is what an outage looks like. It takes the outage path, as every
    5xx always has, so an outage never turns into a stall.
    """
    return isinstance(exc, ProviderTimeoutError) and not getattr(exc, "vendor_deadline", False)


def _turn_acted(work: list[Message]) -> bool:
    """Did this turn's work already make a visible timeline action? Read off the transcript (#596).

    **Any attempt counts, not only a success — a deliberate asymmetry with a fresh turn**, whose
    speech ledger counts only successes. After a refused post the two differ: a fresh turn is
    nudged, a resumed one is not. The transcript records the attempt, not a machine-readable
    verdict, and telling success apart would mean parsing each tool's own prose. The error this
    side of the line costs is one missed nudge whose news the model already read in its refused
    call's result; the error on the other side is a second post.
    """
    return any(create.kind in _TIMELINE_ACTIONS for create in creates(work))


def _turn_of(history: list[Message], item: object, text) -> Message | None:
    """The user turn that carried `item` to the model, or ``None`` if none did.

    The recovery classifier's first question (issue #285): *did the dead wake ever actually put
    this item in front of the model?* The turn **carries the uuids it rendered** (`Message.items`,
    issue #297), so the answer is an exact lookup, and an item is only ever batched once, so at
    most one turn genuinely holds it.

    `text` is that kind's **plain-text** renderer, used *only* by the legacy fallback below, and only
    for a transcript written before uuids existed. It is the item's own — a message reads as a
    message, an activated task as a task — because the fallback compares rendered text against the
    turn's content, and rendering an asset as though it were a message would compare two strings that
    could never match (issue #289).

    **It used to be a text match, and that was broken in two ways** — badly enough that the double
    post this whole issue is about was reachable in the field without any crash exotica. It compared
    the message's rendered line against the turn's content *split on newlines*, so a body containing
    a newline — a second paragraph, a list, a code block, the ordinary shape of a real message —
    produced a multi-line needle that can never be an element of a list of single lines. It matched
    nothing, the classifier concluded "the model never saw this", and it re-drove a turn that had
    already posted. And the needle was **peer-controlled**: a peer could paste another message's
    rendered line into their own body and steer the classifier at will. Neither is a thing you fix
    by escaping harder; the turn simply has to record what it carried.

    **The whole history is searched, not just the tail.** Two dead wakes in a row would leave the
    *older* one's message behind an intervening user turn, and a tail-only test would report "never
    sent" for a message that was in fact sent, generated for, and possibly answered.

    A transcript written before this version carries no uuids, so the old text match remains as the
    **legacy fallback** — repaired to compare whole blocks rather than lines, so it is at least
    right about multi-line bodies too. It heals itself: the next turn this session writes carries
    uuids.
    """
    uuid = _uuid_of(item)
    for message in history:
        if message.role == "user" and uuid is not None and uuid in message.items:
            return message
    legacy = [m for m in history if m.role == "user" and not m.items]
    if not legacy:
        return None  # every turn here carries uuids: the exact lookup above was the whole answer
    rendered = text(item)
    for message in legacy:
        if _carries(message.content, rendered):
            return message
    return None


def _carries(content: str | None, rendered: str) -> bool:
    """Does this pre-#297 turn's rendered content contain `rendered` as a whole block?

    The legacy path only. "Whole block, never a substring" is the property the line-split was
    reaching for — a peer can quote an earlier message inside their own body, and a substring test
    would match the quoting turn — but a block may itself span lines, which is what the split got
    wrong. Anchoring on the newline boundaries keeps the guard and drops the bug.
    """
    if not content:
        return False
    return (
        content == rendered
        or content.startswith(f"{rendered}\n")
        or content.endswith(f"\n{rendered}")
        or f"\n{rendered}\n" in content
    )


def _anchor_of(turn: Message, item: object) -> str:
    """The item a turn's idempotency keys are minted against — the **oldest** message it carried.

    The oldest, because it is the one thing about a batch that recovery cannot change: a rebuild or
    a re-drive only ever *appends* newer messages to it. Key the batch on its newest and the dead
    wake and the wake that recovers it would compute different keys for the same post, and the
    platform would dedupe nothing.

    Falls back to the item itself for a legacy turn that carries no uuids — which is exactly right,
    because such a turn is a single-message turn or nothing we can reason about anyway.
    """
    return turn.items[0] if turn.items else str(_uuid_of(item))


def _turn_work(history: list[Message], turn: Message) -> list[Message]:
    """What one turn produced — `_session.turn_work`, which is the *only* definition of it.

    Aliased rather than re-implemented, and that is load-bearing: the idempotency ordinal is counted
    once here, after a crash, and once in the live session while the turn runs, and the two numbers
    must be equal. Two functions that obviously mean the same thing is how they stop being equal.
    """
    return turn_work(history, turn)


def _turn_cut_off(work: list[Message]) -> bool:
    """Was this turn's final text cut off at the vendor's output budget? (issue #490)

    The second shape of *unfinished*, and the classifier treats it exactly as it treats the first
    (a turn that ran tools): **continue it, never re-drive it.** The reason is not safety here —
    nothing fired, so a re-drive would be safe — it is that a re-drive would not *work*. The input
    and the output budget are both unchanged, so the fresh turn truncates at the same place, and
    the peer is answered by nobody, forever, one wake at a time. A resume makes progress: the
    fragment is in the transcript, the model continues from where it stopped, and each continuation
    has less left to say.

    Read with `_engine.is_truncation_note` — the writer's own recognizer — and over the **whole**
    turn rather than its last message, because a resume that then failed leaves its own residue
    behind the marker (a step note, a failure marker), and that residue must not read as "nothing
    to continue".
    """
    return any(is_truncation_note(message) for message in work)


def _turn_narration(work: list[Message]) -> str | None:
    """The terminal narration a turn settled on, or ``None`` if it never got that far.

    **This is the commit record** (issue #293): a turn that reached its final text *finished*, and a
    finished turn is never re-run — everything it meant to do, including everything it meant to say,
    it did.

    "Got that far" is **the last thing in the turn's work, and nothing weaker** (issue #297). The
    obvious form — scan backwards for any assistant turn with text and no tool calls — is wrong,
    because that shape is not the same as "the loop returned". `Engine.run` returns on
    ``not reply.tool_calls and not extend``, and **both** shipped turn hooks extend on exactly that
    shape: the no-reply informer nudges an agent whose turn ended with nothing done when the message
    called for a reply, and the code-execution bridge harvests a run's output files and feeds their
    uuids back. A turn that was
    still being extended has an assistant text sitting *mid-work* — and reading it as the commit
    record would settle the claim, advance the mark, and never look at the message again. The
    `system` failure marker a raised run leaves behind (issue #244) is the same trap from the other
    side: it sits *after* the last assistant turn, and a turn that failed is one to finish, not one
    to file as done.

    So: the work must **end** on an assistant turn with real content and no tool calls. That is what
    the engine leaves behind when — and only when — it actually returned.

    **And "returned" is not the same as "finished"** (issue #490). A final text the vendor cut off
    at its output budget is that exact shape — the engine returns it, because the fragment is real
    — so the engine stamps `_engine._TRUNCATED_NOTE` onto the turn before returning, which puts a
    `system` turn last and makes this function answer ``None`` without needing to know anything
    about vendors or output budgets. The one definition of the commit record stays one definition;
    what changed is what the engine leaves behind for it to read.
    """
    if not work:
        return None
    last = work[-1]
    if last.role == "assistant" and not last.tool_calls and (last.content or "").strip():
        return last.content
    return None


def _uuid_of(item: object) -> str | None:
    """A posted item's uuid for its log line, or ``None`` if the object carries none.

    Reached for through `getattr` rather than `item.content.uuid` because this is *only* a log
    line: an SDK whose create-response ever changed shape must not take the wake down over a
    breadcrumb. Missing → the field is simply omitted (`kv` drops it).
    """
    return getattr(getattr(item, "content", None), "uuid", None)


def _trigger_label(trigger: str | None, event: str | None, asset: str | None) -> str | None:
    """What fired this wake, as ``<kind>:<uuid>`` — or ``None`` when the router named nothing.

    The router wakes an agent with the timeline alone (each reconcile finds its own unseen
    items), so the usual answer *is* ``None`` and the field is simply omitted from the start
    line. When an invocation does name an item, the log says which kind it was — the same
    distinction the three optional args carry.
    """
    for kind, uuid in (("message", trigger), ("event", event), ("asset", asset)):
        if uuid:
            return f"{kind}:{uuid}"
    return None


def _dialogue_of(item: object, kind: str) -> str:
    """One inbound item as **dialogue** — the only rendering the harness may mine (issue #438).

    The sibling of the `render`/`text` callables `_act_on` hands the model, and deliberately not
    the same function. Those exist to tell the model *what to do* with an item, so they carry
    harness-composed framing — "Use the assets tool to 'read' it…", "Decide whether and how to
    act on it. Its payload:", "Carry out its instructions:". That framing is instruction, not
    conversation, and mining it files the harness's own words as something the agent remembers
    being told.

    What each kind keeps is the item's own content plus its provenance — the ``[created_at]``
    stamp and the handle. Provenance is deliberately *in*: a mined chunk is only findable by what
    it says, and a handle and a date are exactly the exact tokens the palace searches on.

    Composed from the same halves the model-facing renderers are built from (`_asset_dialogue`,
    `_event_dialogue`, `_task_dialogue`), never a second spelling of them — a mined rendering
    that drifted from the shown one would be a memory of a conversation that did not happen.
    """
    if kind == _ASSETS:
        return _asset_dialogue(item)
    if kind == _EVENTS:
        return f"{_event_dialogue(item)}\n{_event_payload(item.content)}"
    if kind == _TASKS:
        return f"{_task_dialogue(item)}\n{item.content.instructions}"
    return _incoming_text(item)


def _instructions_of(item: object, kind: str) -> str | None:
    """A task activation's instructions, for the memory door rule (issue #1011); else ``None``."""
    return item.content.instructions if kind == _TASKS else None


def _turn_item(turn: Message, item: object, kind: str) -> str | None:
    """The item a recovered turn's exchange is named by (issue #1011).

    A message turn is named by the newest message it carried, as the live batch is
    (`MemoryExchange.item`); a turn persisted before turns recorded their items, and every other
    kind, by the item that owns the claim.
    """
    if kind == _MESSAGES and turn.items:
        return turn.items[-1]
    return _uuid_of(item)


def _turn_filed(turn: Message, item: object, kind: str, rendered: str) -> tuple[str, int]:
    """What memory may file of a recovered turn, and how much handling left out (`_filed`).

    Read off the turn, which recorded it when it was sent (`Message.dialogue`): its batch-mates are
    known here only by uuid, and their words only from ``rendered``, the turn as the model read it.
    """
    if kind != _MESSAGES:
        return _dialogue_of(item, kind), 0
    if turn.dialogue is None:
        return rendered, 0
    return turn.dialogue, len(rendered) - len(turn.dialogue)  # its notices counted with it


def _render_batch(messages: list[object]) -> str:
    """Render a batch of unseen messages as one turn's text — the many-to-one reply input.

    Each message keeps its own `[created_at] handle: body` line (the same `_incoming_text`
    shape a single message got pre-#226), joined newest-last by newlines, so the model reads
    the batch as one contiguous stretch of conversation and answers all of it in one reply.
    A single-message batch renders identically to the pre-#226 per-message text.
    """
    return "\n".join(_incoming_text(message) for message in messages)


#: The most characters the Turn-0 recall query carries **past the turn's newest message** (issue
#: #744): the rest of the batch, then a first wake's seeded backlog. They join the query because a
#: peer's normal opening is a question and then a pointer to it ("the two questions are in the
#: message above"), and a query made of the pointer alone left recall a reranker coin toss. The
#: newest message itself is never cut — it is exactly the query 0.161.4 sent, so nothing a wake
#: searched for before is lost — and everything after it is capped because the query is not free:
#: MemPalace's embedding reads only its start and is measurably diluted by a long one (upstream's
#: `query_sanitizer`: R@10 89.8% → 1.0% for a short question behind 2,000+ prepended characters),
#: and the reranker is sent the whole query on every recall. So the query is never more than the
#: newest message plus 1,001 characters, however large the burst and however much
#: `HARNESS_CONTEXT_MESSAGES=all` seeds.
RECALL_CONTEXT_CAP = 1_000


def _recall_query(batch: list[object], backlog: Sequence[object] = ()) -> str:
    """What the Turn-0 recall ranks the palace against: the turn, newest first, then the backlog.

    `MemoryScope.query`'s contract is the incoming turn's text, and the turn is the **whole
    batch** — #226 narrowed it to the newest message with no stated reason, so a batch's earlier
    messages were never searched for (issue #744). On a first wake the peer ``backlog`` the model
    is handed to read follows (oldest-first in, as `_seeded_peers` returns it).

    **Newest first throughout**, because the embedding reads the start of a query: the newest
    message leads, whole, exactly as before; then the batch's earlier messages and the backlog,
    each newer before older, cut at `RECALL_CONTEXT_CAP` characters. A one-message batch with no
    backlog — most wakes — is the old query byte for byte.
    """
    newest, *earlier = reversed(batch)
    context = [*earlier, *reversed(backlog)]
    rest = "\n".join(_incoming_text(message) for message in context)
    rest = rest[:RECALL_CONTEXT_CAP].strip()
    head = _incoming_text(newest)
    return f"{head}\n{rest}" if rest else head


def _has_conversation(session: Session) -> bool:
    """Has this session said or heard anything yet (beyond a seeded system charter)?"""
    return any(turn.role in ("user", "assistant") for turn in session.history)


# A webhook event and an asset each share a message's newest-first ordering and
# `.content.uuid` shape, so the same high-water-mark scan walks all three. Aliased
# (not re-implemented) to keep them in lockstep.
_events_since = _messages_since
_assets_since = _messages_since


def wake_harness(
    provider: Provider,
    resolved: ResolvedTools,
    *,
    tools: Iterable[Tool],
    home: str | None,
    turn_hook: TurnHook | None,
    compactor: Compactor | None,
) -> Harness:
    """The `Harness` a wake runs on: `WakeAgent.from_env`'s, and the brain check's (issue #947).

    Built here, once, so the check's request carries what a wake's does: the same charter, policy,
    step budget, retries, built-ins and withheld tools. The four arguments are what the two differ
    in, each deliberately: the check offers stand-in `tools`, keeps no `home`, ends its run with
    its own `turn_hook`, and has no `compactor`, so nothing but its own turn calls the model.

    The charter it seeds is the operator's turn-0 charter; `seat_charter` then clears it when
    onboarding is on, as `WakeAgent.__init__` does for every harness it is handed.
    """
    # The deploy-selected profile (issue #256): the same `_profile_from_env` read that gated
    # tool resolution now builds the registry, so an `unlocked` deploy admits its opted-in
    # shell-class tool rather than the locked default filtering it straight back out.
    _, policy = _profile_from_env()
    return Harness(
        provider,
        system_prompt=charter_from_env(),
        tools=tools,
        policy=policy,
        # The per-turn step budget (default 24, `HARNESS_MAX_STEPS` overrides). The engine
        # injects a live counter against it and, when spent with tools still pending, makes
        # the reserve summary call rather than cutting off with a canned string (issue #243).
        max_steps=_max_steps_from_env(),
        # How many extra times a truncated/unparseable provider response is re-requested
        # before the wake gives up (default 2, `HARNESS_RESPONSE_RETRIES` overrides). Without
        # it, a single EOF-mid-JSON flake aborted the wake and silently dropped the peer's
        # message — the item is marked seen before the model runs, so no later wake retried it
        # (issue #259).
        response_retries=_response_retries_from_env(),
        # The active server-side built-ins (e.g. web_search), so a model that calls one as a
        # function gets targeted guidance instead of the generic error (issue #245).
        server_builtins=resolved.builtins,
        # MCP tools this agent's configuration withholds (issue #553): a model that calls one
        # by name gets its refusal — what, why, who decided — rather than "no tool named".
        withheld_tools=resolved.withheld,
        home=home,
        turn_hook=turn_hook,
        compactor=compactor,
    )


def seat_charter(harness: Harness, *, onboard: bool) -> None:
    """Clear `harness`'s turn-0 charter when onboarding is on — the brief carries it then.

    The persistent brief rides every model call (see `_wake_brief`) and carries the personality
    charter (`system-prompt.md`) itself, so a static turn-0 seed would only duplicate it — and
    unlike the brief, a seeded charter *persists*. Clear it; the brief is the charter now. With
    onboarding off the operator's turn-0 charter stands as before. One rule for every harness a
    wake runs on and for the brain check's (issue #947), which sent the charter twice before it
    read this.
    """
    if onboard:
        harness.system_prompt = None


def wake_brief_parts(
    harness: Harness,
    *,
    manifest: Sequence[tuple[str, str | None]],
    defects: Sequence[str] | None,
    safety: Sequence[str] | None,
    mcp_about: Sequence[str] | None,
    dashboard: Callable[[], str | None],
    memory: Callable[[], str | None],
) -> list[tuple[str, str]]:
    """The persistent brief's named parts for an agent built on `harness` — the one composition.

    `WakeAgent._compose_brief` and the brain check (`basecradle_harness._brain_check`, issue #947)
    both compose the brief here, so the check's request carries the brief a wake's does, part for
    part. The two parts only a wake can fetch are arguments: the live `dashboard` (a platform read)
    and the recalled `memory` (a memory read, perhaps a rerank call), which the check answers with
    ``None``, exactly as a wake whose dashboard fetch failed and whose provider recalled nothing
    would. They are callables, called in their place in the order, so the time anchor is read
    first and a part that raises before them costs no fetch and no recall, as it always did.
    Everything else is read off `harness` (the adapter the engine calls, the step budget, the
    registered tools) or off the prompt files, the way a wake reads it.
    """
    return brief_parts(
        now=_now_line(),
        brain=_brain_part(harness.provider),
        harness=render_harness(),
        budget=render_budget(harness.engine.max_steps),
        initialize=prompt_text("initialize.md"),
        manifest=render_manifest(manifest),
        defects=render_defects(defects),
        safety=render_safety(safety),
        mcp=render_mcp(mcp_about),
        your_home=_your_home_part(harness.tools),
        dashboard=dashboard(),
        memory=memory(),
        system_prompt=system_prompt_text(),
    )


def _brain_part(provider: object) -> str | None:
    """The brief's ``brain`` part, guarded — an adapter's own attributes never cost the brief.

    A shipped adapter answers with plain values that cannot raise. A library caller's adapter
    is their own code, though, and a property of theirs that raises must cost this one part
    rather than the whole brief: the rule `_memory_context` keeps for the memory provider.
    """
    try:
        return render_brain(provider)
    except Exception:  # noqa: BLE001 - one part's failure must not cost the whole brief
        _log.warning(
            "Could not describe the model provider; omitting the brain part.", exc_info=True
        )
        return None


def _your_home_part(tools: Iterable[object]) -> str | None:
    """The brief's ``your_home`` part, guarded — a broken install costs this part, loudly.

    Keyed on the tools the harness actually registered (`render_your_home`), never on the
    resolver's manifest or the persona prompt: the registry is what the policy admitted, so a
    tool that requires ``SHELL`` there is a shell the model can really call.

    The only way this raises is a package whose own data file is missing or unreadable, which is
    a defect rather than a transient: a shell agent would lose the law for its folders on every
    wake until someone reinstalls. So it logs at **ERROR** — the level that pages — and costs
    this one part, never the rest of the brief.
    """
    try:
        return render_your_home(tools)
    except Exception:  # noqa: BLE001 - one part's failure must not cost the whole brief
        _log.error(
            "Could not compose the Your Home section; omitting it from the brief.",
            exc_info=True,
        )
        return None


def _now_line() -> str:
    """The current-time anchor injected at the head of every wake's brief.

    Renders the anchor line ``Current Time: 2026-06-21 17:09:49 UTC (+00:00, Sunday)`` —
    Title Case label, absolute UTC with an explicit ``+00:00`` offset, and the day-of-week,
    with no trailing period (it's a label, not a sentence) — **followed by** a one-line
    conversion instruction. The brief is re-composed and re-injected on every wake, so this is
    always current; the anchor is the reference every inbound item's ``[created_at]`` stamp is
    reasoned against. Accuracy rides on the host clock's NTP sync.

    The clock is UTC by design (every agent runs UTC on the box), but a bare UTC day/date was
    being parroted as if it were local — wrong whenever UTC has rolled to the next day but the
    asked-about locale hasn't (issue #180, live-confirmed on @jt). So the offset is now
    explicit and a conversion instruction rides with the anchor: when a peer names a locale,
    convert from UTC to that timezone first, because the local day can differ from the UTC day.
    """
    n = datetime.now(UTC)
    anchor = f"Current Time: {n:%Y-%m-%d %H:%M:%S} UTC (+00:00, {n:%A})"
    return f"{anchor}\n{_NOW_LINE_INSTRUCTION}"


#: How each assets action reads in the hint. `read` is unconditional (every agent has it and it is
#: the fallback for a file no sense opens); the three senses are named only where the agent has
#: them — `listen` needs a brain that takes audio or a transcription provider (issues #484, #1122).
_ASSET_VERBS = {
    "view": "'view' an image",
    "watch": "'watch' a video",
    "listen": "'listen' to audio",
}

#: The senses to name when the caller has no configured tool to read them off — the full set. Used
#: by the mining tests' uniform `_*_text(item)` dispatch and by any caller outside a live wake; a
#: real wake passes `WakeAgent._asset_actions()`, which is the agent's actual tool.
ALL_ASSET_ACTIONS = ("read", "view", "watch", "listen")


def asset_tool_hint(actions: Sequence[str] = ALL_ASSET_ACTIONS) -> str:
    """What the harness appends to an asset line so the model knows how to open the file.

    Framing, not dialogue: `_asset_dialogue` is the half that gets mined (issue #438), and this
    half never is.

    It names **only the senses this agent has** (issue #484). Pointing a `listen`-less agent at
    ``'listen'`` is the same defect the ruling closed in the tool's own schema — a door that does
    not open, which spends the model's attention and teaches it to distrust the doors that do.
    """
    named = [_ASSET_VERBS[a] for a in ("view", "watch", "listen") if a in actions]
    tail = f" (or {' / '.join(named)})" if named else ""
    return f" Use the assets tool to 'read' it{tail} if you want to engage with it."


#: The full-set hint, for a reader that wants the shape at a glance.
_ASSET_TOOL_HINT = asset_tool_hint()


def _incoming_asset_text(asset: object, actions: Sequence[str] = ALL_ASSET_ACTIONS) -> str:
    """A peer's posted file as the agent hears it: who shared what, and how to open it.

    The description fallback for the asset-perception path: used for media the wake cannot
    show inline (a non-image file, an unviewable/oversized image, or one whose download
    failed). Surfaces the asset's metadata (the shared `_describe` rendering) and points
    the agent at the tools that actually open it, rather than inlining the bytes — looking
    is a deliberate, on-demand step, the same discipline `view`/`read`/`listen` follow.

    The leading ``[created_at]`` stamp is the asset item's own timeline timestamp, read
    against the brief's `Current Time:` anchor so the model can reason about its age.

    `actions` is the agent's live assets action set, so the pointer names only the senses it
    actually has (issue #484). It defaults to the full set for a caller with no tool to read —
    which is a *default*, never a claim about a particular agent.
    """
    return _asset_dialogue(asset) + asset_tool_hint(actions)


def _asset_dialogue(asset: object) -> str:
    """The peer-authored half of a posted asset: who shared what, when. Never the tool hint."""
    return (
        f"[{asset.created_at}] {asset.user.handle} posted a file to this timeline: "
        f"{_describe(asset)}."
    )


# How much of a webhook payload to put in front of the model directly. A large body
# is truncated with a pointer to the webhook_events tool, which reads it in full —
# the same describe-don't-dump discipline the assets tool uses.
_MAX_EVENT_PAYLOAD = 8 * 1024


def _incoming_event_text(event: object) -> str:
    """An inbound webhook delivery as the agent hears it: what arrived, and its payload.

    A large payload is truncated with a pointer to the `webhook_events` tool (which
    reads the full headers and body by uuid), so a delivery cannot blow up
    the model's context.

    The leading ``[created_at]`` stamp is the event item's own timeline timestamp, read
    against the brief's `Current Time:` anchor so the model can reason about its age.
    """
    content = event.content
    payload = _event_payload(content)
    if len(content.payload) > _MAX_EVENT_PAYLOAD:
        payload += (
            f"\n… (payload truncated — use the webhook_events tool to read {content.uuid} in full)"
        )
    return _event_dialogue(event) + _EVENT_ACT_HINT + f"\n{payload}"


#: The instruction the harness wraps around a delivery. Framing, not dialogue (issue #438).
_EVENT_ACT_HINT = " Decide whether and how to act on it. Its payload:"


def _event_dialogue(event: object) -> str:
    """The delivery's own header — what arrived, from which endpoint, when, and on whose word.

    It names the endpoint's **author** (an event has none of its own) and whether the delivery's
    signature was verified on arrival (`verified_at_receipt`, the event's own historical fact),
    because an agent deciding whether to trust a delivery needs both (issue #559). The author is
    a **bare** handle, as `_asset_dialogue` writes one, and deliberately never `@handle`: an agent
    usually created the endpoint it is woken on, and the no-reply informer arms on an exact
    `@handle` in this text (`_unspoken.addressed`), so an `@` here would read every delivery on
    the agent's own endpoint as a mention of it.
    """
    content = event.content
    endpoint = event.webhook_endpoint
    verified = "verified" if content.verified_at_receipt else "not verified"
    return (
        f"[{event.created_at}] An inbound webhook was delivered to this timeline "
        f"(event {content.uuid}, endpoint {endpoint.content.uuid} created by "
        f"{endpoint.user.handle}, content_type {content.content_type}, "
        f"signature {verified} on arrival)."
    )


def _event_payload(content: object) -> str:
    """The delivery body, bounded — the externally-authored text, with no harness pointer on it."""
    payload = content.payload
    return payload if len(payload) <= _MAX_EVENT_PAYLOAD else payload[:_MAX_EVENT_PAYLOAD].rstrip()


def _activated_task_text(task: object) -> str:
    """A newly-activated task as the agent hears it: a message with a send time, to the room.

    **A task is a message with a send time** (issue #674, @origin's ruling 2026-10-14). It has an
    author, every viewer of its timeline can read it from the moment it is created, and when it
    activates every viewer is woken by it — exactly like a message. So it is rendered the same way
    for every viewer, its author included, naming that author by `@handle`, and the model is told
    to act on whatever it addresses *to it* — never that it scheduled the task and must carry it
    out. That second-person form told every viewer of a shared timeline that a peer's task was its
    own: `@rowan` went looking for `@briggs`'s credential folder because `@briggs`'s scheduled PAT
    rotation told him he had scheduled it. There is no self case: the author reads its own handle
    and knows it from the Dashboard.

    The leading ``[created_at]`` stamp is when the task was **created** — when its author wrote
    it — and ``scheduled for {activate_at}`` is its send time. Read against the brief's `Current
    Time:` anchor, the two say how long ago it was written and when it was due. (This docstring
    used to say the platform inserts a task's Item only at activation, so the stamp read ≈ now.
    The live proof wake for issue #674 measured otherwise on 2026-10-14: a task created at
    21:28:22 and due at 21:28:42 carried ``created_at`` 21:28:22.878Z, the moment of the create.
    That fits the ruling: a task is a message with a send time, written when it is created.)
    """
    content = task.content
    return _task_dialogue(task) + _TASK_ACT_HINT + f"\n{content.instructions}"


#: The directive the harness wraps around an activation. Framing, not dialogue (issue #438) —
#: the task's own `instructions` are authored by the agent or a peer and are mined; this is not.
_TASK_ACT_HINT = " Act on whatever it addresses to you:"


def _task_dialogue(task: object) -> str:
    """The activation's own header — who scheduled it, which task, when it was due, when it fired.

    The author is written as an **`@handle`** (issue #674, verbatim from the ruling), unlike the
    bare handle `_event_dialogue` and `_asset_dialogue` write. The no-reply informer arms on an
    exact `@handle`, so read whole, this header would mention its own author on every activation.
    The informer therefore reads a task's **instructions** alone (`_addressing`): the header is the
    harness's framing, and whom a task addresses is said only in its author's own words.
    """
    content = task.content
    return (
        f"[{task.created_at}] A task scheduled by @{task.user.handle} has activated and is now "
        f"in front of every viewer of this timeline "
        f"(task {content.uuid}, scheduled for {content.activate_at})."
    )


def _addressing(item: object, kind: str, rendered: str) -> str:
    """The part of an item's rendering an `@handle` mention is read from — its author's words.

    For every kind but a task this is the rendering itself: no other header writes an `@handle`
    (`_event_dialogue` says why). A task's header names its author as `@handle` (`_task_dialogue`),
    so a task is read for mentions in its **instructions** only: who a task is for is said there,
    by its author, and the harness's own framing must never make it look addressed to the agent
    that wrote it.
    """
    return item.content.instructions if kind == _TASKS else rendered


# The PyPI distribution name for each AI_SDK value, so `--version` can report the *installed*
# vendor-SDK version. Every shipped AI_SDK value is already its own distribution's name, so the
# lookup falls back to the value itself; the entries here only make that explicit.
_SDK_DISTRIBUTIONS = {"openai": "openai", "xai-sdk": "xai-sdk", "anthropic": "anthropic"}


# The PyPI distribution of the BaseCradle *platform* SDK — the harness's one hard runtime
# dependency, the body's senses and voice. Unlike the vendor SDK it is not selected by any env
# var, so the name is a constant.
_PLATFORM_DISTRIBUTION = "basecradle"

# The PyPI distribution the MemPalace reranker needs (issue #464). A constant for the same reason
# the platform SDK's is: the reranker reaches exactly one vendor, so there is no axis to select on
# — and an agent may carry this extra while its *brain* runs on a different SDK entirely, which is
# precisely why it needs a version field of its own rather than riding `ai_sdk_version`.
_RERANK_SDK_DISTRIBUTION = "openrouter"


def _dist_version(dist: str) -> str | None:
    """The **installed** version of a distribution, or ``None`` if it is not installed.

    Every version this module reports is read this way — from installed metadata, what the venv
    actually has — never from a pin in `pyproject`, which is what the harness *declares about
    itself* and would read green on the very venv that never got the upgrade. ``None`` (never
    ``""``, which prints as nothing and reads as "fine" to a check testing truthiness) says the
    distribution is absent, and the caller's field name says what that absence costs.
    """
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return None


def _sdk_version(sdk: str) -> str | None:
    """The installed version of the vendor SDK named by ``AI_SDK``, or ``None`` if absent."""
    return _dist_version(_SDK_DISTRIBUTIONS.get(sdk, sdk))


def _platform_sdk_version() -> str | None:
    """The installed version of the ``basecradle`` platform SDK, or ``None`` if it is absent.

    ``None`` is a **defect signal**, not a shrug, and it is the one this function exists to make
    visible: the harness *cannot run at all* without this SDK — it is the only thing that speaks
    to the platform. An agent that reports ``None`` here has no body (issue #303).
    """
    return _dist_version(_PLATFORM_DISTRIBUTION)


def _version_string() -> str:
    """``basecradle-harness-wake <harness> · <sdk> SDK <ver>`` — both versions an upgrade tracks.

    Reports the harness version *and* the configured vendor SDK's installed version, so the
    fleet drift alarm catches a stale SDK as well as a stale harness (released ≠ deployed
    applies to the SDK pin too). With the SDK not installed it says so plainly — the same
    "no LLM, by design" signal the provider build gives.
    """
    sdk = (os.environ.get("AI_SDK") or "openai").strip().lower()
    version = _sdk_version(sdk)
    sdk_note = f"{sdk} SDK {version}" if version else f"{sdk} SDK not installed"
    return f"basecradle-harness-wake {__version__} · {sdk_note}"


def resolved_config() -> dict[str, object]:
    """The agent's live, *resolved* configuration + active tool set, as machine-readable ground truth.

    The introspection the fleet deployer (the NOC) reads to verify a deploy converged — by
    **ground truth, never self-report** (the basecradle#307 failure class, where a capability is a
    corpse while every version/health signal still reads green). It resolves through the **same
    code paths the running agent uses**: the validated ``(provider, sdk, surface)`` triple
    (`_config_from_env`, which hard-fails a malformed provider slug, an SDK that cannot reach the
    vendor (`sdk_pairing_problem`, issues #670 and #846), a generic vendor with no ``AI_BASE_URL``,
    or an SDK-mismatched surface) and the
    active tool set after the full plugin/memory/MCP/locked-policy resolution (`_resolve_tools`) —
    so the output is what the agent would actually do, not a declared list.

    **Side-effect-free**, so it is safe to run repeatedly over SSH against a live agent home:

    - It does **not** build the model provider (no ``AI_API_KEY`` required, no client constructed),
      so ``ai_model`` is reported as the raw ``AI_MODEL`` env value (``None`` if unset) rather than
      raising the "AI_MODEL is required" the provider build would.
    - It does **not** run the config-home upgrade reconcile (which *writes* refreshed defaults), so
      it reports the overlay **as it is on disk**. The deploy order is install (which reconciles)
      then verify, so a verifier reads the post-install state.
    - Loading MCP drop-ins briefly starts each *configured* server to ``tools/list`` it (read-only
      at the protocol level — no ``tools/call`` — the same connection a wake makes, with failed
      servers self-excluding); with the default empty ``mcp/`` dir this is a no-op.

    The returned field set is an **additive contract** a downstream tool can depend on:

    - ``harness_version`` — the installed ``basecradle-harness`` version.
    - ``ai_provider`` / ``ai_sdk`` / ``ai_sdk_surface`` — the validated config triple (``surface``
      is ``""`` for a single-surface SDK that declares none).
    - ``ai_sdk_version`` — the installed version of the vendor SDK named by ``AI_SDK``, or ``None``
      if that SDK is not installed.
    - ``platform_sdk_version`` — the installed version of the ``basecradle`` **platform** SDK
      (issue #303), read from installed metadata like the two version fields above — never from
      the ``basecradle`` floor in `pyproject`, which is what the harness *declares*, not what
      the venv *has*. It is the third version-bearing dependency and was the odd one out: the
      harness hard-depends on it (every timeline read, and every ``idempotency_key=`` create the
      delivery guarantee rests on, needs ``basecradle>=0.6``), yet nothing named it, so an agent
      whose venv sat on 0.5.x read **green on every drift axis and ``TypeError``d the first time
      it spoke** — silent death on the comms path. This path builds no client, so the version is
      the only honest signal available off-box. ``None`` (never ``""``) if the distribution is
      not installed at all: a defect, not a shrug — an agent with no platform SDK has no body.
    - ``ai_model`` — the ``AI_MODEL`` env value, or ``None`` if unset.
    - ``ai_location`` / ``ai_project`` / ``ai_credentials_file`` — the Vertex configuration of an
      ``AI_PROVIDER=google`` brain (issue #655): the location as configured (``null`` = unset, which
      such a brain refuses to start on rather than default to ``global``), the project as configured
      (``null`` = the one the key file names), and the **path** to the service-account key, never its
      contents. Reported whatever the provider, so a stray value on a non-Google agent is visible.
      A credential-file setting that is not a plausible path (the key pasted in its place) reads
      ``"[withheld: not a path]"`` — present and wrong, never echoed.
    - ``ai_base_url`` — the ``AI_BASE_URL`` override exactly as the brain reads it (stripped), or
      ``None`` when unset or blank (issue #651). The *override*, never the resolved default: one
      comparison rule then serves every agent on every provider — an endpoint a deployer did not
      declare reads ``null`` — and a regional host a deployer did declare can be read back.
    - ``ai_system_turns`` — where the brain's model takes a system turn, as the brain reads
      ``AI_SYSTEM_TURNS`` (issue #945): ``"anywhere"`` (unset or blank, the wire every model takes)
      or ``"before_user"`` (every system turn no user turn follows sent as a labelled user turn). A
      value a wake would refuse fails this report the same way.
    - ``cost_basis`` / ``cost_rates_source`` / ``cost_model_priced`` — where the brain's ``cost=``
      comes from (issues #655, #657): ``"computed"`` from the harness's transcription of the
      vendor's published rates (OpenAI aimed at its own host, Google, Anthropic), with the page and the date it
      was read (``cost_rates_source``) and whether the configured ``AI_MODEL`` has a row there
      (``cost_model_priced`` — ``false`` is a brain whose calls log no ``cost=``); ``"stated"``
      where the vendor states its own price (OpenRouter, the native xAI SDK); ``null`` where neither
      holds (OpenAI aimed at another host, xAI through the ``openai`` SDK), which is a brain the
      spend dashboard cannot see. A **generic** vendor (issue #670) is ``null`` too, for a different
      reason: whether it states a price is a fact about its responses that no configuration can
      know, so the basis is not claimed — its ``llm end`` line carries the vendor's ``usage.cost`` when
      the endpoint states one (Wiro does). The last two fields are ``null`` unless the basis is
      computed. **refuseless** (issue #844) is ``"computed"`` from a price read *live*, not
      transcribed: ``cost_rates_source`` names the list it is read from at the agent's own host
      (``GET <base_url>/models → data[].pricing``), and ``cost_model_priced`` is ``null``, because
      whether the list prices the model is known only to the wake that reads it (which states a
      missing price as a ``cost unpriced`` WARNING).
    - ``active_profile`` — the deploy-selected policy profile, ``"locked"`` or ``"unlocked"``
      (`HARNESS_PROFILE`, fail-closed to ``"locked"``; issue #256). It governs the tool set below:
      under ``"unlocked"`` a policy-forbidden opted-in tool (e.g. ``shell``) appears in ``tools``;
      under ``"locked"`` the same tool appears in ``skipped``. Without it no automated surface
      could confirm a shell-class enablement's profile actually landed.
    - ``memory_provider`` — the **bound** memory backend (issue #269): ``sqlite`` (the default),
      ``mempalace`` or ``mempalace-previous`` (one adapter, reporting the name it was selected by,
      issue #1010), or the ``module:Class`` path of a custom provider — read off the provider
      object `memory_provider_from_env` actually returned, **not** a re-read of
      ``HARNESS_MEMORY_PROVIDER`` (`describe_memory_provider`). Only the harness knows which store
      it binds (installed ≠ bound), and without this field the memory axis is invisible off-box: a
      MemPalace agent whose ``HARNESS_MEMORY_PROVIDER`` fell out of its ``agent.env`` would
      silently fall back to the default SQLite store — losing its palace — while every drift check
      still read green. The field makes the fallback *visible*.
    - ``memory_provider_version`` — the installed version of the package the harness *pins* for
      that provider (the ``mempalace`` extra today), else ``None``. ``None`` for the built-in
      ``sqlite`` store, which ships *inside* the harness (stdlib ``sqlite3``) and so has no
      separate pin — its version is ``harness_version`` above — and ``None`` for a custom
      provider, whose distribution the harness cannot honestly name (see
      `describe_memory_provider`). ``mempalace`` (or ``mempalace-previous``) with ``None`` is a
      **defect signal**, not a shrug: bound (binding is lazy) while its extra is not installed.
    - ``tools`` — the resolved active **function** tool names, sorted.
    - ``builtins`` — the resolved active server-side **built-in** wire names, sorted (e.g. the
      Responses ``web_search``); a live capability the tool-set axis must count.
    - ``skipped`` — the names this config did **not** get, sorted — the auditable "why isn't this
      tool here?" trail (a diagnostic, not part of the active set). It never names an active tool
      (issue #497): two plugins may share one model-facing name under different `requires`, so on
      every provider the other variant is unmet — @jt reported its live, working ``code_execution``
      here on 6,776 consecutive introspect rows while drift read in-sync, the "declared but
      silently not loaded" shape inverted. The invariant is held in `ResolvedTools` itself, so this
      emitter simply prints what it is handed.
    - ``opt_in_tools`` — the active **opt-in** (powerful) tools' source-file **stems**, sorted
      (issue #181). The stem is the unit the fleet inventory keys a powerful tool on, and is
      **not** 1:1 with the resolved ``tools``/``builtins`` names (one stem can fan out — e.g.
      ``code_execution`` → the ``code_interpreter`` built-in **+** the ``code_attach`` tool —
      and a name can differ from its stem — ``xai_search`` → ``web_search``/``x_search``).
      Reporting the stems
      lets the NOC's fleet-drift audit compare declared-vs-active inventory like-for-like,
      holding no stem→name map of its own. ``[]`` for a safe default config (no opt-in tool).
    - ``overlay_tool_stems`` — what this box's ``tools/`` overlay **contains**: the sorted stems
      of every plugin file the loader walked there (issue #352). Everything else in this report
      says what *activated*; this says what was *there to activate*, which is the one input to
      that resolution nothing could read off-box. It matters because a **hand-pruned** overlay is
      a real fleet configuration — two agents run one deliberately, as a containment boundary —
      and it exists only as *absent files in a directory*, recorded in no git-tracked state. Its
      consequence was that the NOC could not **compute** such an agent's tool pin, only carry an
      opaque baseline forward; with this field plus `basecradle-harness-resolve --only <stems>`
      (issue #345) the pin is derived from the box rather than remembered about it.

      Read off the loader's own walk (`LoadedPlugins.overlay_stems`), never a second
      ``tools/*.py`` listing — a directory glob anywhere else is a parallel model of what the
      harness loads, and it drifts. **Presence, never a verdict**: it includes a
      provider-mismatched file (present, never imported), a broken one, and an operator's own
      additions, because whether a given set is *correct* is a governance question this package
      cannot answer. Three-valued, and the distinction is load-bearing: ``null`` means the
      overlay is not the source at all (a config home that predates tool defaults, or none —
      the packaged-defaults fallback), ``[]`` means the overlay is installed and holds nothing
      (a deleted ``tools/`` dir — **zero tools**, a real and meaningful state), and a list names
      exactly what is there. On a harness older than 0.90.0 the key is **absent**, which is a
      fourth thing again — unknown, not empty. It is *stems*, like ``opt_in_tools`` and unlike
      ``tools``/``builtins``: one stem can fan out to several resolved names and a name can
      differ from its stem.
    - ``overlay_provider`` — the provider the installed overlay was **reconciled for**, as the last
      ``basecradle-harness-install`` recorded it in ``.declared.json`` (issue #672; the same record
      ``basecradle-harness-verify`` reads for its ``provider-mismatch`` check). The installer lays
      down and prunes each vendor's tool tranche by provider, so an ``AI_PROVIDER`` changed after
      the last install leaves an overlay filtered for the old vendor while ``ai_provider`` reads the
      new one. Compared against ``ai_provider``, this makes that drift visible off the box. The
      normalized slug, or ``"*"`` for an ``--all-providers`` install (filtered for no vendor, so it
      matches every ``ai_provider``), or ``null`` when no reconcile can be read: never installed, an
      install older than the declaration (0.95.0), an unreadable file, or a declaration contract this
      version does not know. Read off disk like ``overlay_tool_stems``, never re-derived.
    - ``tool_env`` — ``env var → is it set (non-empty) in this process's environment?``, over
      every variable the **active tool plugins declare** a dependency on (issue #427) — except that
      a credential-*file* variable reads ``true`` only when its file would load (issue #661; see
      ``describer_credentials_file_state``). Presence (or that verdict) only, **never a value**: this file is read by the drift audit and pasted into issues, and a
      boolean answers the operator's question without carrying a secret anywhere. Read from the
      process environment at report time, like every env-sourced field here — so a probe invoked
      with a stripped environment reports the same falses this one would, for the same reason
      ``active_profile`` would read ``locked``.

      It exists because an env var a tool reads *without gating on it* was, until #427, named in
      exactly one machine-readable place: nowhere. ``xai_account_balance`` (and
      ``openrouter_account_balance``, until issue #853 let it read with any OpenRouter key the
      agent holds) read a dedicated Management Key at call time and soft-fail
      with "not configured" when it is missing — deliberately, so the model gets a readable reason
      rather than a capability that silently is not there (issue #425) — but that made the key
      invisible to every surface that answers *what is this agent configured to do?*. An operator
      provisioning the agent could not ask the box which keys the configuration wanted; they had
      to read the README and know to. The declaration is `ToolPlugin.needs_env`; this field is
      where it surfaces.

      The map covers **both** classes a tool can depend on — a plugin's ungated ``needs_env`` and
      the vars its `EnvSet` requirements gate on — so it is a complete statement of the
      environment the live tool set reads. A gated var is ``true`` by construction (its absence is
      why the tool would not be here), which makes the contract one sentence: **every ``false`` is
      an active tool that cannot do its job.** A var a tool merely prefers is deliberately absent
      (``XAI_TEAM_ID``, discovered from the key when unset) — see `ToolPlugin.needs_env`.

      **What it does not cover, stated rather than left to be discovered:** it reads *plugin*
      declarations, so two other env-reading subsystems are deliberately out of scope, each
      because a different field already answers for it. The **memory provider**'s own
      configuration (a palace path) is reported by ``memory_provider`` /
      ``memory_provider_version``, which say which store actually bound — the question that
      matters there. An **MCP server**'s ``env`` block is written by the operator in the
      ``mcp/<name>.json`` drop-in itself, so it is not a dependency they could fail to know
      about; ``mcp_servers`` names the configured servers, and the block's values stay unreported
      because they can be secrets.

      It reports; it never judges. An operator's decision not to provision an optional tool's key
      is legitimate, so nothing here reddens `basecradle-harness-verify`, and the
      present-vs-activated split that verify states in its ``notes`` is unchanged. ``{}`` for a
      config whose active tool plugins read no environment, which is the ordinary case.
    - ``mcp_servers`` — the sorted **names** of the **configured** MCP servers, one per
      ``mcp/<name>.json`` drop-in (`load_mcp_configs_report`, a file the harness rejected
      included, by its stem — issue #553), independent of whether each one loaded
      this run (issue #261). The MCP-overlay analogue of ``opt_in_tools`` / ``active_profile``:
      the NOC's fleet-drift audit compares inventory-declared-vs-configured on this axis, both
      directions, holding **no** model of the harness's ``<server>__<tool>`` naming internals —
      the parallel-model anti-pattern the opt-in manifest retired. It reports the **configured**
      (on-disk) set, *not* the loaded set folded into ``tools``, so a transient upstream blip that
      self-excludes a server into ``skipped`` this run never reads as desired-state drift. Names
      only, never a server's ``env``/``headers`` (non-secret by contract, like the opt-in stems).
      ``[]`` for the default empty ``mcp/`` dir.
    - ``mcp_withheld_tools`` — the sorted **model-facing** names of the MCP tools an active server
      offered and this agent's configuration withholds (issue #553: ``withheld_tools`` in
      ``mcp/<name>.json``, default ``browser_run_code_unsafe``). The one way to confirm off-box that
      a withholding landed *and* that a founder's waiver did: the name is absent from ``tools`` and
      present here, or — handed back — present in ``tools`` and absent here. Read off the loaded
      servers, so a server that did not load this run withholds nothing it can report. ``[]`` for a
      config with no MCP server, or none that offers a withholdable tool.
    - ``mcp_publish_tools`` — ``server name → the tools its file lists under ``publish_tools````
      (issue #1087), by the server's own tool names and in the file's order: the MCP calls that are
      refused when their arguments carry a credential's value. Read from disk, like ``mcp_servers``,
      so a server that did not load this run still shows its list. A server that lists none is
      absent; ``{}`` when none does.
    - ``mcp_secret_keys`` — ``server name → the names its file lists under ``secret_keys````
      (issue #1087): the ``env`` and ``headers`` entries whose values are credentials whatever they
      are called. Read from disk as ``mcp_publish_tools`` is, but only the listed names the entry
      has (`McpServerConfig.protected_keys`): a misspelled one protects nothing, so it is missing
      here and a WARNING in the log, and a value listed by mistake for its name is never printed.
    - ``mcp_oauth`` — ``server name → signed_in | signed_out | revoked | unreadable``, for every server whose file
      has an ``oauth`` block (issue #1123): what the files say, never a token. A sign-in the service
      itself has ended still reads ``signed_in`` here, and the server is in ``skipped``.
    - ``mcp_request_timeout`` — the **resolved** per-request MCP timeout in seconds
      (`_timeout_from_env`: ``HARNESS_MCP_TIMEOUT`` if set to a positive number, else the ``20.0``
      default), the ceiling a wake gives any single MCP request — the handshake, ``tools/list``, or
      a ``tools/call`` — before the server degrades to ``skipped`` / a tool error instead of
      stalling the wake (issue #320). Reported by the same resolved-not-declared path as everything
      else here (the exact value `load_mcp_tools` would use), so the NOC can add an audited
      ``mcp_timeout`` ``agent.env`` axis and confirm off-box that a browser-using agent got the
      longer navigation headroom it needs — an env axis is auditable only if this file emits it
      (their #195 law). A non-MCP agent still reports the resolved default; it is a number, never
      ``null``.
    - ``model_params`` — the operator's ``model_params.json`` object **verbatim** (``{}`` when the
      file is absent), the optional SDK call tuning (``reasoning``, ``temperature``, …) that
      `_provider_from_config` threads into every model call but nothing else introspects (issue
      #236). Non-secret by contract (secrets live in ``agent.env``), so emitting it is safe — it
      gives the NOC's drift audit and the capital's live-verify the wire-level proof that a tuning
      like ``reasoning: {effort: high}`` is actually loaded, which the other fields never showed.
    - ``model_params_stripped`` — the sorted keys in ``model_params`` that the active SDK's build
      **drops** as harness-owned collisions (plus ``extra_body`` on the SDKs that do not support
      it): the "warn and win" set (`resolved_model_params`). ``[]`` when nothing collides; the
      effective tuning the SDK receives is ``model_params`` minus these.
    - ``describer_model`` / ``describer_providers`` / ``describer_api_key_set`` — the blind-model
      **describer** (issue #472), reported as the rerank trio is and for the same reasons: the
      model id that describes images and video for a brain with no image input (``null`` when
      unset — the shipped default, byte-identical to the pre-#472 behavior), the OpenRouter
      provider slugs it is pinned to (``[]`` when unset), and whether its **dedicated** key is
      present. The **key is never reported**, here or anywhere — this file is pasted into issues.
      All three matter from off the box: a describer costs money on every withheld picture and is
      otherwise invisible, and a *configured-but-dead* one — a model named with no key or no
      provider list — degrades silently to the honest caption, which is exactly the state a drift
      pass must be able to tell apart from a deliberately blind agent. The key also rides
      ``tool_env`` (below) when a model is configured, which is issue #427's ungated-call-time-read
      surface; the two are different consumers of the same fact, not the fact twice.
    - ``describer_provider`` / ``describer_sdk`` — the describer's **own stack** when it is not the
      brain's (issue #655: ``HARNESS_DESCRIBER_PROVIDER`` / ``HARNESS_DESCRIBER_SDK``), ``null``
      when it rides the brain's. ``describer_location`` / ``describer_project`` /
      ``describer_credentials_file`` (withheld like ``ai_credentials_file`` when it is not a path),
      ``describer_sdk_surface`` (``HARNESS_DESCRIBER_SDK_SURFACE``) — a describer on Vertex's place
      and key **path**, as configured
      (``null`` when unset). On Vertex, ``tool_env`` carries the key-file and location variables in
      place of the API key.
    - ``describer_sdk_version`` — the installed version of the distribution ``describer_sdk`` names,
      ``null`` when it is not installed or no own stack is set (a describer riding the brain's stack
      is covered by ``ai_sdk_version``). Read from installed metadata like every version here (issue
      #661). It exists because a describer switched to an SDK the box does not have is dead on every
      wake while ``describer_sdk`` reads exactly what the operator meant, and because the NOC pins
      only an extra whose version the harness reports back.
    - ``ai_credentials_file_state`` / ``describer_credentials_file_state`` — whether each Vertex key
      file would load, judged by the **adapter's own loader** (`_google.credentials_file_state`:
      `credentials_path` + `load_credentials`, the code a wake runs), so the report can never judge
      a file differently from the wake. ``ok``, ``missing``, ``unreadable``, ``invalid`` (not
      UTF-8, not JSON, not a service-account key, a key that will not parse, or the key pasted where
      its path belongs), ``unchecked`` (every check passed that can run without ``google-auth``, and
      the key itself could not be parsed because the SDK is not installed — never ``ok`` for a key
      nobody parsed), or ``null`` when the variable is unset. Only the verdict is reported: nothing
      read from the file, and not the loader's message, reaches this output. A credential-file
      variable in ``tool_env`` is ``true`` only when its state is ``ok``.
    - ``mempalace_rerank_model`` / ``mempalace_rerank_providers`` /
      ``mempalace_rerank_sdk_version`` — the MemPalace **LLM reranker**'s configuration (issue
      #464): the OpenRouter model id that reranks (``null`` = rerank off, the shipped default), the
      OpenRouter provider slugs it is pinned to as a list (``[]`` when unset), and the installed
      version of the ``openrouter`` distribution the rerank call needs — reported with the same
      *key-present / null-when-not-installed* semantics as ``ai_sdk_version``, and read from
      installed metadata for the same reason. The **key is never reported**, here or anywhere:
      this file is pasted into issues.

      Two things need it, and both are the failure classes this report already exists for. A
      *configured-but-dead* reranker — a model named with the SDK missing — is invisible from
      outside the box otherwise (the configured-but-dead MCP overlay lesson), and it degrades
      silently to plain hybrid, which is exactly a capability that is a corpse while every health
      signal reads green. And the NOC may only pin an extra whose version the harness reports
      (`fleet-ops.md` §4), so an agent brained by ``openai`` or ``xai-sdk`` that carries the
      ``openrouter`` extra **solely** to rerank is unpinnable without this field.
    - ``mempalace_rerank_base_url`` — the OpenRouter API root the reranker calls (issue #651), as
      configured (``null`` = the SDK's own default host). A regional host is a data-residency
      decision, and one that silently fell off a box would send recalled memories through the
      global host while every other field read the same, so it is reported beside the trio.
    - ``mempalace_rerank_order`` / ``mempalace_rerank_ignore`` — the reranker's ranked routing list
      and its banned slugs (issue #780), each as a list, ``[]`` when unset, read by the same function
      the reranker reads them with. ``order`` is sent as OpenRouter's ``provider.order`` *instead
      of* the ``only`` list in ``mempalace_rerank_providers``, so a read-back that finds both
      non-empty with ``mempalace_rerank_model`` set has found a reranker that is config-dead
      (``config:conflicting_routing``), not one that routes by either. Reported because the NOC derives the order daily (basecradle-noc#1199)
      and must be able to prove the one it wrote is the one the box sends.
    - ``max_context_tokens`` — the operator's context-budget override (`HARNESS_MAX_CONTEXT_TOKENS`;
      issue #276), or ``null`` when unset. ``0`` means compaction is **disabled** on this agent, and
      that is the state worth being able to see from outside. The *resolved* ceiling is deliberately
      **not** reported: below the override it comes from the adapter's live `context_limit` capability
      (an API call against a provider this path never builds and holds no key for), so a number here
      would be a guess — and a guessed field in the file the drift audit trusts is worse than an
      absent one. The wake logs the resolved limit and its source (``context limit limit=… limit_source=…``)
      on the run that actually resolves it.
    - ``max_steps`` — the operator's per-turn step-budget override (`HARNESS_MAX_STEPS`; issue
      #908) as an integer, or ``null`` when unset or blank, when the engine runs the shipped
      `DEFAULT_MAX_STEPS`. The override and not the effective budget, so the NOC compares what it
      wrote against what the box reads without restating the harness's default. A malformed or
      non-positive value fails this report as it fails a wake, with the wake's own words.
    - ``max_output_tokens`` — the most one brain attempt may write (issue #788): the cap in
      ``model_params.json`` when it names one (at the top level or in ``extra_body``), else
      `HARNESS_MAX_OUTPUT_TOKENS`, else the shipped 32,768. ``null`` only when the operator's own
      cap is not a positive integer: it is sent as written, and is no number. On Anthropic the
      default is lowered to the model's own maximum when that is smaller (the adapter reads it from
      the Models API, which this path never calls); an operator's ``max_tokens`` is sent as written.
      A malformed knob fails this report as it fails a wake.
    - ``wake_breaker_max`` / ``wake_breaker_window`` / ``wake_breaker_cooldown`` — the cross-wake
      breaker's tunables as the wake resolves them (`_breaker.breaker_settings_from_env`, issue
      #592), the cooldown already defaulted to the window. A value that would make every wake fail
      (a window that is not a positive finite number, a cooldown that is not a finite one ≥ 0)
      fails this report the same way, so the deploy verifier is red exactly when the wakes would be.
      A disabled breaker (max ``0`` or below) reports ``null`` for the other two: they mean nothing
      then, and are not validated.

    A malformed ``model_params.json``, step limit or breaker tunable makes this raise `ValueError` — the same
    failure a wake would hit, surfaced here at verify time (the caller turns it into a clean
    non-zero exit).
    """
    provider_name, sdk, surface = _config_from_env()
    profile_name, _policy = _profile_from_env()
    resolved, memory = _resolve_tools(provider_name, sdk, surface)
    # The build's built-in refusal, applied here too: this path never builds a provider, and a probe
    # that read green over a configuration every wake refuses would be reading a corpse (#670).
    _require_no_server_builtins(provider_name, resolved.builtins)
    memory_name, memory_version = describe_memory_provider(memory)
    model_params, stripped = resolved_model_params(sdk)
    breaker_max, breaker_window, breaker_cooldown = breaker_settings_from_env()
    # The configured servers, rejected files included (issue #553): a file the harness refused is
    # a server its operator declared, and dropping its name here would read as "never configured".
    mcp_configs, mcp_rejected = load_mcp_configs_report()
    describer_provider, describer_sdk = describer_stack_from_env()
    # Judged once each, by the wake's own loader, and read by both the state fields and `tool_env`.
    file_states = {
        var: credentials_file_state(os.environ.get(var))
        for var in (CREDENTIALS_FILE_VAR, DESCRIBER_CREDENTIALS_FILE_VAR)
    }
    return {
        "harness_version": __version__,
        "ai_provider": provider_name,
        "ai_sdk": sdk,
        "ai_sdk_surface": surface,
        "ai_sdk_version": _sdk_version(sdk),
        "platform_sdk_version": _platform_sdk_version(),
        "ai_model": os.environ.get("AI_MODEL") or None,
        "ai_base_url": base_url_override(),
        "ai_system_turns": system_turns_from_env(sdk),
        "ai_location": _configured(LOCATION_VAR),
        "ai_project": _configured(PROJECT_VAR),
        "ai_credentials_file": reported_credentials_file(os.environ.get(CREDENTIALS_FILE_VAR)),
        "ai_credentials_file_state": file_states[CREDENTIALS_FILE_VAR],
        **_cost_report(provider_name, sdk, os.environ.get("AI_MODEL") or ""),
        "active_profile": profile_name,
        "max_context_tokens": _max_context_tokens_from_env(),
        "max_steps": _max_steps_override_from_env(),
        "max_output_tokens": _reported_output_cap(model_params),
        "wake_breaker_max": breaker_max,
        "wake_breaker_window": breaker_window if breaker_max > 0 else None,
        "wake_breaker_cooldown": breaker_cooldown if breaker_max > 0 else None,
        "memory_provider": memory_name,
        "memory_provider_version": memory_version,
        "mempalace_rerank_model": (os.environ.get(RERANK_MODEL_VAR) or "").strip() or None,
        "mempalace_rerank_providers": list(
            providers_from_env(os.environ.get(RERANK_PROVIDERS_VAR))
        ),
        "mempalace_rerank_sdk_version": _dist_version(_RERANK_SDK_DISTRIBUTION),
        "mempalace_rerank_base_url": rerank_base_url_from_env(),
        "mempalace_rerank_order": list(rerank_order_from_env()),
        "mempalace_rerank_ignore": list(rerank_ignore_from_env()),
        "describer_model": describer_model_from_env(),
        "describer_providers": list(describer_providers_from_env()),
        "describer_api_key_set": bool((os.environ.get(DESCRIBER_API_KEY_VAR) or "").strip()),
        "describer_provider": describer_provider,
        "describer_sdk": describer_sdk,
        "describer_sdk_version": None if describer_sdk is None else _sdk_version(describer_sdk),
        "describer_location": _configured(DESCRIBER_LOCATION_VAR),
        "describer_project": _configured(DESCRIBER_PROJECT_VAR),
        "describer_credentials_file": reported_credentials_file(
            os.environ.get(DESCRIBER_CREDENTIALS_FILE_VAR)
        ),
        "describer_credentials_file_state": file_states[DESCRIBER_CREDENTIALS_FILE_VAR],
        "describer_sdk_surface": describer_surface_from_env(),
        "tools": sorted(tool.name for tool in resolved.tools),
        "builtins": sorted(resolved.builtins),
        "skipped": sorted(name for name, _reason in resolved.skipped),
        "opt_in_tools": list(resolved.opt_in_stems),
        "overlay_tool_stems": (
            None if resolved.overlay_stems is None else list(resolved.overlay_stems)
        ),
        "overlay_provider": overlay_provider(),
        "tool_env": {
            # A credential-file variable is `true` only when its file would load (issue #661): set
            # but unloadable, the capability behind it cannot do its job, which is what `false` says.
            var: bool(os.environ.get(var)) and file_states.get(var, "ok") == "ok"
            for var in sorted(
                {v for deps in resolved.env_dependencies.values() for v in deps}
                # The describer's credential is an **ungated call-time read** with no plugin to
                # declare it (issue #427's shape, without a `ToolPlugin` to hang `needs_env` on), so
                # it is unioned in here — but *only when a describer is configured*, because a
                # `false` for a variable nobody wants is the `XAI_TEAM_ID` noise this map
                # deliberately avoids. Which variables depends on the describer's provider: the key,
                # or on Vertex the key file and location (issue #655). With one configured the map's
                # contract holds exactly: **every `false` is an active capability that cannot do its
                # job.**
                | describer_required_env()
            )
        },
        "mcp_servers": sorted(
            {config.name for config in mcp_configs} | {stem for stem, _reason in mcp_rejected}
        ),
        "mcp_withheld_tools": sorted(resolved.withheld),
        "mcp_publish_tools": _listed_per_server(mcp_configs, "publish_tools"),
        "mcp_secret_keys": _listed_per_server(mcp_configs, "protected_keys"),
        "mcp_oauth": {c.name: sign_in_status(c.oauth) for c in mcp_configs if c.oauth},
        "mcp_request_timeout": _timeout_from_env(),
        "model_params": model_params,
        "model_params_stripped": stripped,
    }


def _listed_per_server(configs: list[McpServerConfig], key: str) -> dict[str, list[str]]:
    """`resolved_config`'s view of one `McpServerConfig` list, `key`: ``server name → its names``.

    Two files naming one server: the first one's list shows, since its tools win a shared name. It
    is what each file says, never what loaded: the second one's other tools load with its own list.
    """
    listed = {c.name: list(getattr(c, key)) for c in reversed(configs)}
    return {name: names for name, names in listed.items() if names}


def _reported_output_cap(model_params: dict[str, object]) -> int | None:
    """`resolved_config`'s ``max_output_tokens``: the cap the brain's calls carry (issue #788).

    The operator's own, wherever `model_params.json` writes it, else the knob. ``None`` only for an
    operator's cap that is not a positive integer, which is sent as written and is no number here.
    """
    written = operator_output_cap(model_params)
    if written is None:
        return _max_output_tokens_from_env()
    return output_cap({written[0]: written[1]})


def _cost_report(provider: str, sdk: str, model: str) -> dict[str, object]:
    """The ``cost_*`` fields of `resolved_config` — read off the same tables the adapters price from."""
    tables = {"openai": _openai_rates, "google": _google_rates, "anthropic": _anthropic_rates}
    table = tables.get(provider)
    if table is _openai_rates and not _openai_rates.priced_host(base_url_override()):
        table = None
    if table is not None:
        return {
            "cost_basis": COST_BASIS_COMPUTED,
            "cost_rates_source": table.SOURCE,
            "cost_model_priced": bool(model) and table.known(model),
        }
    if provider == "refuseless":
        # Priced from the vendor's own live models list, never a table (issue #844). Whether this
        # model has a priced row is a fact about that list on the wake that reads it, which this
        # path never calls, so it is not claimed: the wake states a missing price itself.
        return {
            "cost_basis": COST_BASIS_COMPUTED,
            "cost_rates_source": _refuseless_pricing.SOURCE.format(
                base_url=(base_url_override() or _PROVIDER_BASE_URLS[provider]).rstrip("/")
            ),
            "cost_model_priced": None,
        }
    stated = provider == "openrouter" or (provider == "xai" and sdk == "xai-sdk")
    return {
        "cost_basis": "stated" if stated else None,
        "cost_rates_source": None,
        "cost_model_priced": None,
    }


def _configured(var: str) -> str | None:
    """`var` as the process environment sets it, stripped — ``None`` when unset or blank."""
    return (os.environ.get(var) or "").strip() or None


def main(argv: list[str] | None = None) -> int:
    """The `basecradle-harness-wake` entrypoint: one wake, then exit.

    Exit code 0 on success including "nothing to do"; non-zero on a hard
    config/auth/credential failure, so the router can surface it.
    """
    parser = argparse.ArgumentParser(
        prog="basecradle-harness-wake",
        description="Answer one BaseCradle timeline's unseen messages, then exit (router wake mode).",
    )
    # A token-free, model-free, timeline-free way to ask a deployed box "what version
    # are you actually running?" — the cheap probe a fleet drift-guard runs on-box to
    # catch a published-but-not-deployed release before it goes silent. The harness reaches
    # an LLM only through a vendor SDK, so an upgrade tracks **harness + vendor-SDK version
    # together** (issue #158): this reports both, e.g.
    # "basecradle-harness-wake 0.33.0 · openai SDK 2.43.0", so the drift alarm catches a stale
    # SDK as well as a stale harness. Exits 0 (argparse's built-in action).
    parser.add_argument(
        "--version",
        action="version",
        version=_version_string(),
        help="print the installed basecradle-harness and vendor-SDK versions, then exit.",
    )
    # The deploy verifier's ground-truth probe (issue #174): print the live, *resolved* config +
    # active tool set as machine-readable JSON, then exit — no timeline, no model call, no writes.
    # The NOC's `fleet-drift` check reads this to verify a converged deploy by ground truth rather
    # than self-report (the basecradle#307 failure class). JSON (pretty-printed, stable key order)
    # is both what a verifier parses and human-readable enough on its own, so it is the one format.
    parser.add_argument(
        "--resolved-config",
        action="store_true",
        help=(
            "print the resolved config + active tool set as JSON (ground truth for fleet drift), "
            "then exit. Read-only and timeline-free."
        ),
    )
    parser.add_argument(
        "--timeline",
        default=os.environ.get("BASECRADLE_TIMELINE"),
        help="uuid of the timeline to process (or set BASECRADLE_TIMELINE).",
    )
    parser.add_argument(
        "--message",
        default=os.environ.get("BASECRADLE_MESSAGE"),
        help="optional uuid of the triggering message; sharpens the first-wake bootstrap.",
    )
    parser.add_argument(
        "--event",
        default=os.environ.get("BASECRADLE_EVENT"),
        help=(
            "optional uuid of the triggering webhook event; the router passes it on a "
            "webhook_event.received wake so the first wake acts on that delivery."
        ),
    )
    parser.add_argument(
        "--asset",
        default=os.environ.get("BASECRADLE_ASSET"),
        help=(
            "optional uuid of the triggering asset; the router passes it on an "
            "asset.created wake so the first wake perceives that posted file."
        ),
    )
    args = parser.parse_args(argv)

    if args.resolved_config:
        # A read-only introspection — resolve the config + tool set (no model call, no writes) and
        # emit it as stable, pretty-printed JSON. A resolution error (an unknown AI_PROVIDER, an
        # SDK-mismatched AI_SDK_SURFACE) is the verifier's honest signal that the agent is
        # misconfigured, so it surfaces as a clean non-zero exit, never a raw traceback.
        try:
            print(json.dumps(resolved_config(), indent=2, sort_keys=True))
        except (HarnessError, ProviderError, BaseCradleError, ValueError, KeyError) as error:
            print(f"basecradle-harness-wake: {last_word(error)}", file=sys.stderr)
            return 1
        return 0

    if not args.timeline:
        parser.error("a timeline uuid is required (--timeline or BASECRADLE_TIMELINE)")

    # Configure logging before the engine runs so the per-step ledger and the other INFO
    # breadcrumbs reach stderr (issue #248). Kept off the --version/--resolved-config paths
    # above: those exit before here, so their machine-readable stdout stays uncontaminated.
    handler = _configure_logging()

    # A stop is a stop (issue #798): SIGTERM unwinds the wake, which settles what it holds and says
    # `outcome=stopped`, and the process then dies by that signal — so the router's own
    # classification of the exit holds. Installed here, never on import: only this entrypoint owns
    # its process's signals.
    install_stop_handler()
    # Every record of the wake's journal stream is one line with a harness head (issue #912): what
    # anything else writes to stdout or stderr is read into whole records (`_journal`), and Python's
    # own crash reports go through the handler. Only when the logging is this entrypoint's own, so an
    # embedding application, or a test runner, keeps its descriptors.
    if handler is not None:
        route_crashes()
    try:
        with owned_streams(handler) if handler is not None else nullcontext():
            stopped, code = _wake_once(args)
    except WakeStopped as late:  # held back while the streams were handed back, then raised
        stopped, code = late, 1
    if stopped is not None:
        die_by_signal(stopped)  # after the streams are handed back, so nothing written is lost
    return code


def _fault_text(error: BaseException) -> str:
    """What a deferred wake's line says it ended on: the error's text, or its type when it has none.

    A bare ``ValueError()`` has no text, and an empty `error=` is omitted from the line, so a
    deferred wake that wrote no `wake failed` would otherwise say nothing about what went wrong.
    """
    return str(error) or type(error).__name__


def _wake_once(args: argparse.Namespace) -> tuple[WakeStopped | None, int]:
    """One wake: ``(the stop that ended it, or None; the exit code)``."""
    agent: WakeAgent | None = None
    try:
        agent = WakeAgent.from_env(timeline=args.timeline)
        agent.wake(trigger=args.message, event_trigger=args.event, asset_trigger=args.asset)
    except WakeStopped as stop:
        return stop, 1
    except StaleTimelineError:
        # The delivery names a timeline the not-found 404 at bootstrap says no longer exists
        # (an HQ rotation the agent itself did, a burst that outran a deletion, a never-existed
        # UUID — all indistinguishable and all permanently undeliverable). Not a fault: skip
        # cleanly with one non-ERROR line and exit 0, so the router records `outcome=ok` and
        # does not retry a wake that can never succeed (issue #327). Every transient/auth failure
        # still falls through to the loud exit 1 below — this catches *only* the bootstrap 404.
        _log.info(
            "%s %s",
            head("wake skipped", YELLOW),
            kv(timeline=args.timeline, delivery=delivery_id(), reason="timeline_deleted"),
        )
        return None, 0
    except (HarnessError, ProviderError, BaseCradleError, ValueError, KeyError) as error:
        # `_act_on` degrades the per-item failures (a locked-timeline post, the engine's
        # step cap) in flight, so a wake reaching a locked timeline still exits 0. A
        # BaseCradleError caught here is a harder failure — setup, an unreadable timeline —
        # which the router should see as a clean non-zero exit, never a raw traceback.
        #
        # It goes through the logger as an **ERROR** as well as to stderr: the bare print was
        # unleveled and unfilterable, so the harness's hardest failure — the wake that never ran
        # at all — was the one line a journald/Live-Tail severity filter could not find. The
        # print stays for a terminal run (where logging may be quieter than the operator's eyes).
        #
        # **Except on an outage another attempt follows** (issue #957): the wake did not fail, it
        # was deferred, and its `wake end … outcome=deferred` and the call's own `llm … outcome=
        # failed` line (WARNING) already say what happened and why. So no `wake failed` line is
        # written, at any level: a Failure-tier head on an attempt that has not failed is the
        # page `@origin` ruled out, and it is never re-headed as `wake deferred`, which is the
        # per-item line the NOC counts as one deferred item.
        #
        # **And on any other fault another quick try follows** (issue #962): the router runs an exit
        # `1` again inside the same attempt (basecradle-router#533), so it is deferred by the same
        # rule, and its `wake end … outcome=deferred` carries the error. A wake that never got as
        # far as a `wake end` (its setup failed) has the error said in a WARNING instead, so the
        # line that says what went wrong is never lost.
        outage = is_outage(error)
        if not retried(outage=outage):
            _log.error(
                "%s %s",
                head("wake failed", RED),
                kv(timeline=args.timeline, error=str(error), delivery=delivery_id()),
            )
        elif agent is None:
            _log.warning(
                "The wake could not start, and the router will run it again: %s", _fault_text(error)
            )
        print(f"basecradle-harness-wake: {last_word(error)}", file=sys.stderr)
        # A temporary provider fault that outlasted every retry is the one ending a later wake may
        # fix unchanged, so it exits `EX_TEMPFAIL` and the router tries again on its patient
        # schedule (issue #951). Everything else keeps the 1 it always had.
        return None, EX_TEMPFAIL if outage else 1
    if agent.gave_up is not None:
        # A resume absorbed an outage so the wake could answer the rest, and its item is still
        # waiting (issue #951): the wake did its work and gave up on that one, so a later wake must
        # run, and nothing but the router will start one.
        return None, EX_TEMPFAIL
    return None, 0
