"""Garbage-collect the on-box artifacts of timelines that no longer exist.

When a Timeline is destroyed on the BaseCradle platform, nothing on the fleet
server is cleaned up by itself: the harness persists per-timeline state under
``$HARNESS_HOME`` (chiefly the session transcript, which holds the full
conversation) and has no deletion handler. So a destroyed timeline's content
would survive indefinitely on the box. This module is the periodic **orphan
sweep** that GCs those artifacts — the ``basecradle-harness-cleanup`` entrypoint.

**Sweep-only, by design (settled with the founder).** The platform's
``timeline.deleted`` Event Delivery event is best-effort/droppable, so event-driven
cleanup can never be trusted alone. A periodic sweep is mandatory regardless, and
the *same* sweep cleans up already-deleted timelines for free: the first run on a
box is the backfill — past and future deletions are one identical code path. No
router or Rails change is involved; we are not consuming ``timeline.deleted``.

**The classify switch is the whole feature's safety.** Each referenced UUID is
checked with one cheap ``client.timelines.get(uuid)`` and the *only* outcome that
purges is a clean ``NotFoundError`` (404, confirmed deleted). Every other
outcome — the timeline still exists (200), the agent was merely removed as a
viewer (403), or *any* transient failure (connection, rate-limit, 5xx) — keeps
the artifacts. A platform outage must never be read as "everything deleted" and
trigger a mass purge: we default to **keep** on anything that is not a 404.

**Memory is deliberately out of scope and is never touched.** The sweep operates
only on the seven artifact dirs below; it never enumerates, and so never deletes,
``memory.db`` (+ ``-wal``/``-shm``) or the MemPalace palace dir. If a peer told
the agent its birthday on a since-deleted timeline, the agent must still remember
it. See the CLAUDE.md "Security invariants" section.

The seven artifact kinds, all under ``$HARNESS_HOME``, keyed by timeline UUID with
the same ``quote(..., safe='')`` filename convention the stores already use:

================  ==========================================================
Kind              Path
================  ==========================================================
Session           ``sessions/timeline%3A<uuid>.json``  (source ``timeline:<uuid>``)
High-water marks  ``marks/<uuid>.txt``, ``marks/<kind>/<uuid>.txt``
Seen-set (tasks)  ``seen/<kind>/<uuid>.txt``
Claims            ``claims/<kind>/<uuid>/*.claim``  (per-uuid directory)
Wake-breaker      ``breaker/<uuid>.wakes``, ``breaker/<uuid>.tripped``
Billing-blocked   ``billing/<uuid>.blocked``  (out-of-funds debounce, issue #336)
Outage-notified   ``outage/<uuid>.notified``  (outage-notice debounce, issue #951)
================  ==========================================================

**Settled claims are pruned on timelines that still exist** (issue #526). A claim is
removed once it is final and its item is covered by its kind's record, and `ClaimStore.claim`
refuses a covered item, so a pruned claim can never be won again (`prune_settled_claims`).

**Stranded temps are swept on every run, whatever their timeline** (issue #526). Each atomic
write stages a temp, and a writer killed inside the write window leaves it behind with nothing to
remove it: a copy of a conversation beside a live transcript, a copy of a live token beside
``agent.env``. `prune_stranded_temps` removes those — by exact name, in the exact places the
harness stages writes, and only once `STRANDED_AFTER` has passed and any pid the writer stamped is
dead — so no live writer's temp is ever touched. It reaches outside ``$HARNESS_HOME`` in two places
and only by name: the env file's directory and the top level of the directory MemPalace reads its
config from (`_mempalace.cli_config_dir`, never the palace beneath it).

**A hosted MCP server's kept sign-in goes a month after the last config that used it** (issue #1123).
The harness keeps the live refresh token of each sign-in (``<config home>/mcp-oauth/``,
`_mcp_oauth`); one that no file in ``mcp/`` has carried for `SIGN_IN_KEPT_FOR` belongs to nothing
(`prune_orphaned_sign_ins`).

**A long shell output saved under ``$HARNESS_HOME`` goes after a week** (issue #1037). The shell tool
saves one there only where the agent's home has no ``~/scratch``, and expires them itself at every
command; this reaches the ones of an agent that has stopped running any (`prune_shell_outputs`).

**A refused write fails the run, loudly** (issue #536). The fleet unit sandboxes this sweep to
exactly the places it writes — ``ProtectHome=read-only`` plus a ``ReadWritePaths`` for each, so
the OS enforces the founder's boundary that an agent's own property in its home is never ours to
touch. That fence can only be *wrong* in the safe direction: a sweep that cannot write, never one
that writes too much. But a cleanup that silently stops cleaning is the Green-While-Absent shape
this repo names elsewhere, and nothing else on the box would ever notice — reads are deliberately
unrestricted, so a wrong sandbox still enumerates every artifact and still classifies it deleted,
and only the unlink comes back ``EROFS``. So every removal this module decides to make and cannot
is logged at **ERROR naming the path** (`_note_blocked`) and makes the run **exit non-zero**, which
is what systemd turns into a failed unit. One refusal never aborts the rest of the sweep.

The sweep is idempotent and crash-safe: a re-run re-derives the artifact set from
disk, and a half-done purge finishes on the next run. The *purge* has no concurrency
hazard — a 404 timeline is terminal, so no live wake for it can be in flight (a
wake on a deleted timeline already errors in ``WakeAgent.__init__``). The claim
*prune* does run beside live wakes, and its safety is `ClaimStore.claim` refusing
what it removed (see `prune_settled_claims`), never the absence of a wake. And it makes
**no provider/LLM call anywhere** (the "zero token burn at rest" fleet rule); the
only cost is one ``timelines.get`` per referenced UUID.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from basecradle._exceptions import BaseCradleError, ForbiddenError, NotFoundError

from basecradle_harness._basecradle import _as_uuid, _client_from_env, _configure_logging
from basecradle_harness._install import config_home
from basecradle_harness._mcp import load_mcp_configs_report
from basecradle_harness._mcp_oauth import STAGED_SUFFIX, STATE_DIR
from basecradle_harness._mempalace import _CLI_CONFIG_FILE, cli_config_dir
from basecradle_harness._observability import RED, Rendered, head, kv, last_word
from basecradle_harness._shell import OUTPUT_DIRNAME, expired_outputs
from basecradle_harness._token import TEMP_PREFIX, TEMP_SUFFIX
from basecradle_harness._version import __version__
from basecradle_harness._wake import (
    _PRUNED_THROUGH,
    _SEEN_KINDS,
    ClaimStore,
    LockUnavailable,
    MarkStore,
    SeenStore,
    _process_alive,
)

_log = logging.getLogger("basecradle_harness")

#: The session ``source`` a wake runs under (``WakeAgent.source``), so a timeline's
#: transcript file is ``sessions/{quote("timeline:<uuid>")}.json``. Only sessions whose
#: decoded source carries this prefix are timeline artifacts — a ``github:`` session is a
#: different channel and is never swept.
_TIMELINE_SOURCE_PREFIX = "timeline:"

#: A transcript staged by `Session._save`'s atomic write and left behind by a process killed
#: mid-save: ``sessions/<quoted-source>.json.<pid>-<token>.tmp`` (issue #297).
#:
#: It is swept because of what it *contains*. On success the temp is renamed into place and on an
#: exception it is removed, so one only exists when a wake was killed inside the write window — and
#: it then holds **the entire conversation**. A sweep that purged `…json` and walked past
#: `…json.4213-9f2c.tmp` would report a deleted timeline as purged while leaving its transcript on
#: the box forever, which is precisely the outcome this module exists to prevent.
_SESSION_TEMP = re.compile(r"^(?P<source>.+)\.json\.(?P<stamp>[^.]+)\.tmp$")

#: A mark staged by `MarkStore.set` and left behind by a process killed mid-write:
#: ``marks/<quoted-timeline>.txt.<pid>.tmp`` (messages) or ``marks/<kind>/…`` (issue #526). It is
#: purged with its timeline, and swept as a stranded temp on a live one.
_MARK_TEMP = re.compile(r"^(?P<timeline>.+)\.txt\.(?P<pid>\d+)\.tmp$")

#: How long a staged temp must sit untouched before the sweep calls it **stranded** (issue #526).
#:
#: Every temp below lives for one atomic write: stage, (fsync), rename or link, and a handler removes
#: it on an exception. Only a writer killed *inside* that window — `SIGKILL`, the OOM killer, a power
#: loss, where no handler runs — leaves one behind, and then nothing ever removes it: the orphan
#: sweep reaches a session temp only once its timeline is deleted, and nothing reaches the rest at
#: all. A write takes milliseconds, so an hour is far past any live one. Where the writer stamps its
#: pid, the pid must also be dead: a temp is removed only when **both** say its writer is gone, so a
#: live writer's temp is never touched even if the two clocks or pid namespaces disagree.
STRANDED_AFTER = 60 * 60

#: ``claims/<kind>/<timeline>/<uuid>.claim.<pid>.tmp`` — `ClaimStore._write`, staging a commit,
#: an abandon, or the claim a take-over writes.
_CLAIM_WRITE_TEMP = re.compile(r"^.+\.claim\.(?P<pid>\d+)\.tmp$")

#: ``claims/<kind>/<timeline>/.pruned-through.<pid>.tmp`` — `ClaimStore.advance_pruned_through`.
_WATERMARK_TEMP = re.compile(rf"^{re.escape(_PRUNED_THROUGH)}\.(?P<pid>\d+)\.tmp$")

#: ``claims/<kind>/<timeline>/.<uuid>.<wake>.new`` and ``….takeover.new`` — the populated records
#: `ClaimStore.claim` and `ClaimStore.reclaim` link into place. A take-over *token*
#: (``.<uuid>.takeover.<owner>``) never ends in ``.new``, so it can never match.
_CLAIM_LINK_TEMP = re.compile(r"^\..+\.new$")

#: ``.basecradle-env.<random>.tmp`` beside the env file — `_token._atomic_write`. It holds a copy of
#: the whole env file, **live ``BASECRADLE_TOKEN`` included** (mode 600).
_ENV_TEMP = re.compile(rf"^{re.escape(TEMP_PREFIX)}.+{re.escape(TEMP_SUFFIX)}$")

#: ``<MemPalace's config dir>/.config.json.<hex>.tmp`` — `_mempalace._write_cli_config`. It holds
#: the MemPalace CLI config, which can carry an embeddings API key.
_MEMPALACE_TEMP = re.compile(rf"^\.{re.escape(_CLI_CONFIG_FILE)}\.[0-9a-f]+\.tmp$")


#: How long a sign-in outlives the last config that used it, counted from the first sweep that found it
#: unused. Not shorter: a config taken away and put back carries the provisioned refresh token, which
#: the first renewal spent, so only the kept one can still sign that server in.
SIGN_IN_KEPT_FOR = 30 * 24 * 60 * 60

#: The empty file beside an unused sign-in whose age is how long it has been unused.
_UNUSED_SUFFIX = ".unused"


@dataclass
class SweepSummary:
    """The one-line outcome of a sweep: how each referenced timeline was classified.

    ``checked`` is every distinct UUID enumerated from the artifact dirs;
    ``purged`` + ``kept`` + ``kept_forbidden`` + ``skipped_transient`` partition it. ``purged``
    counts a timeline the sweep *acted on*, which is why `blocked` is a separate list and not a
    fifth bucket: a purge that could not remove everything is still the purge of that timeline,
    and what went wrong is a property of the **paths**, not of the classification.
    """

    checked: int = 0
    purged: int = 0
    kept: int = 0
    kept_forbidden: int = 0
    skipped_transient: int = 0
    #: Settled claims removed this run from timelines that still exist (`prune_settled_claims`).
    pruned_claims: int = 0
    #: Stranded temps removed this run, on any timeline or none (`prune_stranded_temps`).
    stranded_temps: int = 0
    #: Every path this run decided to remove and could not (`_remove`, issue #536). Each one was
    #: logged at ERROR when it happened; a non-empty list is what makes `main` exit non-zero.
    blocked: list[Path] = field(default_factory=list)

    def __str__(self) -> str:
        return self.line()

    def line(self) -> Rendered:
        """The summary as the record the sweep logs: the harness's own words, so `Rendered`."""
        return Rendered(
            f"cleanup sweep: checked {self.checked} timeline(s) — "
            f"purged {self.purged}, kept {self.kept}, "
            f"kept-forbidden {self.kept_forbidden}, skipped-transient {self.skipped_transient}; "
            f"pruned {self.pruned_claims} settled claim(s), "
            f"removed {self.stranded_temps} stranded temp(s); "
            f"blocked on {len(self.blocked)} path(s)"
        )


def enumerate_artifacts(home: Path) -> dict[str, list[Path]]:
    """Map each referenced timeline UUID to the on-disk paths that belong to it.

    Scans the seven artifact dirs under ``home``, parsing each timeline UUID out of a
    filename/dirname and URL-decoding it (``unquote``), the exact inverse of the
    ``quote(..., safe='')`` the stores write with — so encode/decode round-trips. The
    returned paths are what a purge deletes, so this is the single source of truth for
    *what exists* (re-deriving it each run is what makes the sweep idempotent).

    A path is a plain file for every kind except claims, where the per-UUID *directory*
    ``claims/<kind>/<uuid>/`` (holding its items' ``.claim`` records) is the unit to remove.
    """
    artifacts: dict[str, list[Path]] = {}

    def add(uuid: str, path: Path) -> None:
        artifacts.setdefault(uuid, []).append(path)

    # Session transcripts — `sessions/{quote(source)}.json`. Only timeline-sourced
    # sessions are ours; a `github:`/other channel session decodes without the prefix
    # and is left strictly alone (it has nothing to do with a deleted timeline).
    #
    # …and any transcript *staged* by the atomic save and orphaned by a killed wake
    # (`<name>.json.<pid>-<token>.tmp`, see `_SESSION_TEMP`). It holds the whole
    # conversation, so purging the transcript while leaving the temp would purge nothing.
    sessions = home / "sessions"
    if sessions.is_dir():
        for path in sessions.iterdir():
            if path.name.endswith(".json"):
                encoded = path.name[: -len(".json")]
            elif staged := _SESSION_TEMP.match(path.name):
                encoded = staged.group("source")
            else:
                continue
            source = unquote(encoded)
            if source.startswith(_TIMELINE_SOURCE_PREFIX):
                add(source[len(_TIMELINE_SOURCE_PREFIX) :], path)

    # Marks — `marks/<uuid>.txt` (messages, the original flat layout) and
    # `marks/<kind>/<uuid>.txt` (assets, webhook_events). `rglob` catches both depths.
    marks = home / "marks"
    if marks.is_dir():
        for path in marks.rglob("*.txt"):
            add(unquote(path.stem), path)
        for path in marks.rglob("*.tmp"):  # …and a mark a killed write staged (`_MARK_TEMP`)
            if staged := _MARK_TEMP.match(path.name):
                add(unquote(staged.group("timeline")), path)

    # Seen-sets — `seen/<kind>/<uuid>.txt` (tasks today; any future kind for free).
    seen = home / "seen"
    if seen.is_dir():
        for path in seen.rglob("*.txt"):
            add(unquote(path.stem), path)

    # Claims — a per-uuid directory `claims/<kind>/<uuid>/` of the timeline's `.claim` records.
    # The directory is the unit to purge, so track it (not its individual files).
    claims = home / "claims"
    if claims.is_dir():
        for kind_dir in claims.iterdir():
            if not kind_dir.is_dir():
                continue
            for uuid_dir in kind_dir.iterdir():
                if uuid_dir.is_dir():
                    add(unquote(uuid_dir.name), uuid_dir)

    # Wake-breaker — `breaker/<uuid>.wakes` and `breaker/<uuid>.tripped`.
    breaker = home / "breaker"
    if breaker.is_dir():
        for path in breaker.glob("*"):
            if path.suffix in (".wakes", ".tripped"):
                add(unquote(path.stem), path)

    # Billing-blocked markers — `billing/<uuid>.blocked` (issue #336). A stale marker for a deleted
    # timeline is inert (that timeline never re-wakes), but it lives beside the other per-timeline
    # stores and is purged with them so a deleted timeline leaves nothing behind on the box.
    billing = home / "billing"
    if billing.is_dir():
        for path in billing.glob("*.blocked"):
            add(unquote(path.stem), path)

    # Outage-notice markers — `outage/<uuid>.notified` (issue #951), the same shape and the same
    # reason: a deleted timeline leaves nothing behind.
    outage = home / "outage"
    if outage.is_dir():
        for path in outage.glob("*.notified"):
            add(unquote(path.stem), path)

    return artifacts


def purge(paths: list[Path], *, blocked: list[Path]) -> list[Path]:
    """Delete the artifact paths for one timeline — files unlinked, dirs removed wholesale.

    Tolerant of a missing path (a concurrent or prior partial purge) **and of a per-path
    failure**: a single un-deletable artifact is stepped over, never raised — so one bad file
    can't abort the sweep and strand every other orphan timeline this run, which is what makes
    ``sweep`` resilient and the re-run idempotent. Only ever called with paths that
    ``enumerate_artifacts`` produced, so it can never reach ``memory.db`` or the palace.

    Stepping over is not the same as saying nothing: each failure is recorded in `blocked`, and
    a run that blocked on anything exits non-zero (`_remove`, `main`).

    It also **returns what it was refused on this call**, which the shared `blocked` list cannot
    answer: that list is de-duplicated across the whole run, so "did anything change in it?" is
    not the same question as "did this purge go through?" — and a caller that asked the first one
    would tell an operator a timeline was purged on the run where a second pass had already named
    the same path.
    """
    return [path for path in paths if not _remove(path, blocked=blocked)]


def _remove(path: Path, *, blocked: list[Path]) -> bool:
    """Remove one artifact — a file, or a directory with everything under it — or say why not.

    True when the path is gone, **including when it was never there**; False when the box refused
    it. The return is the caller's only honest signal (see `purge`), because `blocked` is shared
    across the run and de-duplicated.

    **A removal the sweep decided to make and could not is a failure of the run** (issue #536),
    and this is the one function that decides so. The fleet's cleanup unit is sandboxed to
    exactly the places this module writes — ``ProtectHome=read-only`` plus a
    ``ReadWritePaths`` for each (``deploy/basecradle-harness-cleanup@.service``) — so a sandbox that is
    *wrong*, because ``$HARNESS_HOME`` moved or the path list went stale, surfaces here and
    nowhere else: reads are deliberately unrestricted, so the enumeration still finds every
    artifact and the classify still says "deleted", and only the unlink comes back ``EROFS``.
    Logged at ``WARNING`` with a zero exit, as it was before #536, that is a sweep reporting
    success having deleted nothing, for as long as nobody reads the journal — the
    Green-While-Absent shape. So the path is named at **ERROR** and recorded in `blocked`, which
    is what makes the run exit non-zero and systemd mark the unit failed.

    **Every `OSError` counts; there is no allow-list of errnos.** ``EROFS`` and ``EACCES`` are
    what a systemd sandbox produces today, but enumerating the ways an OS can refuse is the same
    disease as a vendor cap table — the observable fact is that the artifact is still on the box,
    and that is what is reported. A path that is merely *gone* is the opposite and is never a
    failure: a concurrent ``--timeline`` purge or a half-done prior run is the ordinary case, and
    ``missing_ok`` covers it.

    The strict `rmtree` is deliberate where the old code passed ``ignore_errors=True``: that
    swallowed the refusal *and* its errno, so a denied directory purge was previously invisible
    even at ``WARNING``. A refusal now stops the walk with a real error, a second best-effort
    pass takes whatever the refusal did not cover, and the directory is reported only if it is
    still there. **The salvage pass is not optional and applies to every error class**, a
    vanished child included: `rmtree` re-raises on the first failure and abandons the rest of the
    walk, so a `FileNotFoundError` from a sibling removed by a concurrent ``--timeline`` purge
    would otherwise leave the directory standing while this reported it gone. A symlink is
    unlinked rather than walked, because `rmtree` refuses one outright, and "still there" is
    `_present`, which is neither `exists` (a **dangling** symlink is still an entry to remove) nor
    `lexists` (which answers *False* for a path it was refused a look at — the very shape a wrong
    sandbox produces).

    **Looking is its own step, because looking can be refused too — and the two halves of that
    cover different Python versions, which is why both are needed.** Up to 3.12 `Path.is_dir`
    re-raises every `OSError` but `ENOENT`/`ENOTDIR`/`EBADF`/`ELOOP`, so an `EACCES` from that
    `stat` escapes this function, escapes `sweep`, and abandons every orphan timeline behind it —
    with nothing in `blocked` and a raw traceback where the one-line diagnosis should be. From
    3.13 it swallows the same error and answers *False*, so the path falls through to `unlink`,
    is refused there, and it is `_present` that has to refuse to call that a removal. Get either
    one wrong and the sweep is silently green on half the version matrix.

    **The honest limit: this can only see a denial it actually attempts.** A run with nothing to
    remove cannot tell a correct sandbox from a broken one, so a green run is evidence about this
    run and never a proof of the unit's `ReadWritePaths`.
    """
    try:
        directory = path.is_dir() and not path.is_symlink()
    except OSError as error:
        _note_blocked(path, error, blocked=blocked)  # we could not even look
        return False
    try:
        if directory:
            shutil.rmtree(path)
        else:
            # `missing_ok` closes the exists()->unlink() TOCTOU (a concurrent --timeline
            # purge, a crash-recovery overlap) without a raise.
            path.unlink(missing_ok=True)
    except OSError as error:
        if directory:
            shutil.rmtree(path, ignore_errors=True)  # take what the refusal did not cover
        if _present(path):
            _note_blocked(path, error, blocked=blocked)
            return False
    return True  # gone, or the salvage pass finished the job, or it raced away under us


def _present(path: Path) -> bool:
    """Is there still an entry at `path`? **Unknown counts as yes** (issue #536).

    `os.path.lexists` cannot answer this question: it swallows *every* `OSError` and returns
    ``False``, so a path inside a directory this process may not search — exactly what a sandbox
    narrower than the sweep produces — would read as removed, and a refused unlink would be
    reported as a job well done. Only the two errnos that actually mean "nothing is there" are
    taken as an answer; anything else is the box refusing to tell us, and **a removal we cannot
    confirm is a removal we do not claim**. `lstat` rather than `stat`, so a dangling symlink is
    still an entry to remove.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True  # refused a look: we cannot say it went, so we say it did not
    return True


def _note_blocked(path: Path, error: OSError, *, blocked: list[Path]) -> None:
    """Record a path the sweep was designed to clean and could not: ERROR, by name (issue #536).

    One spelling for all three passes — a purge, a settled-claim prune, a stranded-temp removal —
    so a new pass cannot invent a quieter one. The head is a verdict about a unit of work, so it
    is colored (`head`); the path is the field an operator needs to fix the sandbox.

    **A path is recorded once per run.** Two passes can reach the same file — a deleted timeline's
    stranded session temp is both an artifact to purge and a temp to sweep — and if the first is
    refused the second will be too. Counting that path twice would put "blocked on 2 path(s)" in
    front of an operator who has one file to fix, and saying it twice at ERROR adds nothing to the
    first line, which already named it.
    """
    if path in blocked:
        return
    blocked.append(path)
    _log.error("%s %s", head("cleanup blocked", RED), kv(path=str(path), error=str(error)))


def prune_settled_claims(home: Path, *, blocked: list[Path]) -> int:
    """Remove the settled claims of timelines that still exist; return how many (issue #526).

    A claim used to outlive its purpose by the life of its timeline: one file per message, asset,
    delivery and task the agent ever handled. This removes one when its item is **covered** —
    at or below its kind's high-water mark in uuid order, or in the task seen-set — and its record
    is final (`ClaimStore.prune_settled`). An `in-flight` claim is never touched.

    Coverage alone is not what makes it safe, and the reason is the design. A wake that listed an
    item before the mark passed it can still reach `claim` for it, hours later: a wake's lifetime
    is not bounded (it drains every item one turn at a time, and the router sets no timeout), and a
    mark can move backward under a concurrent wake or go missing altogether. So
    `ClaimStore.claim` refuses a covered item itself. For a mark-backed kind the sweep first raises
    the **pruned-through watermark** to the mark, durably and never downward, and only then
    unlinks under it; for tasks the seen-set is already that record. Either way, anything removed
    here was refusable before it was removed. Both steps hold the claims directory's exclusive
    lock, which `claim` holds shared across its check and its link, so a wake deciding whether to
    take an item is never overtaken by the unlink.

    A kind with no record yet (no mark, an empty seen-set) is left alone, and so is a timeline
    whose watermark cannot be read: an unreadable watermark is logged and never overwritten.

    **The ways this pass can fail are graded, because they are different facts** (issue #536),
    and only one of them is a broken sandbox. Exactly one is: an `OSError` out of the two calls
    that **write** — the watermark `advance_pruned_through` replaces, the claims `prune_settled`
    unlinks — puts the claims directory in `blocked` and exits the run non-zero. Everything else
    is a `WARNING` and a clean exit, and each exclusion is load-bearing rather than defensive:

    - **Reading the record is not a write, so it is a separate step** (`marks.get`, `seen.all`,
      the `_fsync` that makes the seen-set durable). Under `ProtectHome=read-only` a read is never
      refused, so a failure here is *not* a sandbox symptom — and reporting it would name the
      claims directory, which is writable and is not the file that failed, under a message telling
      the operator their `ReadWritePaths` are too narrow.
    - **A lock that cannot be had is the designed skip**, not a refusal (`LockUnavailable`). A
      filesystem that does not do `flock` (some NFS mounts) would otherwise put *every* claims
      directory on the box in `blocked`, on *every* run, forever — the exact failure the watermark
      exclusion below exists to avoid, at the scale of the whole host.
    - **A path that is merely gone is never a failure** (`FileNotFoundError`): a concurrent
      ``--timeline`` purge, or the timer sweep overlapping a manual one, is the ordinary case
      `advance_pruned_through`'s own docstring contemplates. This is `_remove`'s rule, here.
    - **An unparseable watermark stays a `WARNING`** (`ValueError`): the prune correctly declines
      to overwrite a value it cannot read, nothing is denied us, and promoting it would turn one
      corrupt file into a unit that fails on every run forever.
    """
    claims = ClaimStore(home)
    marks = MarkStore(home)
    seen = SeenStore(home)
    pruned = 0
    for kind_dir in _entries(home / "claims"):
        kind = kind_dir.name
        for folder in _entries(kind_dir):
            if not folder.is_dir():
                continue
            timeline = unquote(folder.name)
            # Step one: read the record coverage stands on. Nothing here writes, so nothing here
            # can be refused by the sandbox, and a failure is never reported as one.
            try:
                if kind in _SEEN_KINDS:
                    handled = seen.all(timeline, kind=kind)
                    if not handled:
                        continue  # no record yet: nothing here is provably settled
                    record = seen._path(timeline, kind)
                    _fsync(record)  # the record, and its name, are on disk before any unlink
                    _fsync(record.parent)
                    mark = None
                else:
                    handled = None
                    mark = _as_uuid(marks.get(timeline, kind=kind))
                    if mark is None:
                        continue  # no mark to stand on: nothing here is provably settled
            except (OSError, ValueError) as error:
                _log.warning("cleanup: left %s claims on %s unread: %s", kind, timeline, error)
                continue

            # Step two: the writes — raise the watermark, then unlink under it.
            try:
                if handled is not None:
                    covered = handled.__contains__
                else:
                    through = claims.advance_pruned_through(timeline, kind=kind, mark=mark)

                    def covered(uuid: str, through=through) -> bool:
                        item = _as_uuid(uuid)
                        return item is not None and item <= through

                gone = claims.prune_settled(timeline, kind=kind, covered=covered)
            except (LockUnavailable, FileNotFoundError, ValueError) as error:
                # Declined, not refused: no lock to be had, the directory went under us, or a
                # watermark that does not hold a uuid. Nothing about the box is wrong.
                _log.warning("cleanup: left %s claims on %s unpruned: %s", kind, timeline, error)
                continue
            except OSError as error:
                # Refused a write it was designed to make: name the directory and fail the run.
                _note_blocked(folder, error, blocked=blocked)
                continue
            if gone:
                pruned += len(gone)
                _log.info(
                    "cleanup: pruned %d settled %s claim(s) on timeline %s",
                    len(gone),
                    kind,
                    timeline,
                )
    return pruned


def _fsync(path: Path) -> None:
    """Flush `path` (a file or a directory) to disk: a seen-set appended without one must not be
    lost to a power loss that keeps the unlinks of the claims it covers."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prune_stranded_temps(
    home: Path, *, blocked: list[Path], now: float | None = None
) -> list[Path]:
    """Remove every temp a killed write left behind, on live timelines too (issue #526).

    The orphan sweep removes a *session* temp only once its timeline is deleted, and nothing else
    ever removed a stranded temp at all. So a wake killed mid-save left a full copy of the
    conversation beside the live transcript for the life of the timeline, and a killed token
    refresh left a copy of a live ``BASECRADLE_TOKEN`` beside ``agent.env`` forever. This pass looks
    in exactly the places the harness stages writes, for exactly the names it stages them under:

    ==============================================  ===================================  =======
    Temp                                            Writer                               Pid
    ==============================================  ===================================  =======
    ``sessions/<source>.json.<pid>-<token>.tmp``    `Session._save`                      yes
    ``marks/[<kind>/]<timeline>.txt.<pid>.tmp``     `MarkStore.set`                      yes
    ``claims/…/<uuid>.claim.<pid>.tmp``             `ClaimStore._write`                  yes
    ``claims/…/.pruned-through.<pid>.tmp``          `ClaimStore.advance_pruned_through`  yes
    ``claims/…/.<uuid>.<wake>[.takeover].new``      `ClaimStore.claim` / ``reclaim``     no
    ``.basecradle-env.<random>.tmp``                `_token._atomic_write`               no
    ``<cli_config_dir>/.config.json.<hex>.tmp``     `_mempalace._write_cli_config`       no
    ==============================================  ===================================  =======

    A temp is removed when it is older than `STRANDED_AFTER` **and**, where it carries one, its pid
    is not a live process. The env temp is looked for beside ``BASECRADLE_ENV_FILE`` and in the
    config home (where ``agent.env`` lives); the MemPalace one only at the top level of the
    directory upstream reads its config from (`_mempalace.cli_config_dir`, the publisher's own
    answer), which is never walked, so the palace beneath it is never reached. Nothing that does not
    match one of those names is ever touched, and a temp that cannot be *read* is left for the next
    run — while one that cannot be **removed** is a refused write, so it is named at ERROR and
    recorded in `blocked`, exactly as a purge is (issue #536).

    **One exception, by the capital's decision on issue #1026:** a MemPalace config directory the
    sweep cannot write to is reported at WARNING, naming the directory and its temp, and skipped,
    never a failed run. Since upstream chooses that directory (``~/.config/mempalace`` on a box
    whose ``~/.mempalace`` holds no install), a new agent can be stood up before its unit's
    ``ReadWritePaths`` names it, and a sweep failed on every run until then pages for a temp it can
    say plainly it cannot reach. Where MemPalace is not installed nothing published through it, so
    there is no such temp and the pass skips it, and a lookup that fails any other way is named at
    WARNING and skipped too.
    """
    now = time.time() if now is None else now
    removed: list[Path] = []

    def consider(path: Path, pid: int | None, *, writable: bool = True) -> None:
        try:
            age = now - path.stat().st_mtime
        except OSError:
            return  # gone already, or unreadable: nothing to decide
        if age < STRANDED_AFTER or (pid is not None and _writer_alive(pid)):
            return  # young enough to be mid-write, or its writer is still alive
        if not writable:  # MemPalace's config directory only, by the decision on issue #1026
            _log.warning(
                "cleanup: cannot write MemPalace's config directory %s, so its stranded temp %s is "
                "skipped; the sweep's unit needs that directory in ReadWritePaths",
                path.parent,
                path.name,
            )
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            _note_blocked(path, error, blocked=blocked)
            return
        removed.append(path)
        _log.info("cleanup: removed stranded temp %s (untouched %.0fs)", path, age)

    for path in _entries(home / "sessions"):
        if staged := _SESSION_TEMP.match(path.name):
            pid, _, _ = staged.group("stamp").partition("-")
            consider(path, int(pid) if pid.isdigit() else None)

    for folder in [home / "marks", *_entries(home / "marks")]:
        for path in _entries(folder):
            if staged := _MARK_TEMP.match(path.name):
                consider(path, int(staged.group("pid")))

    for kind in _entries(home / "claims"):
        for folder in _entries(kind):
            for path in _entries(folder):
                if written := _CLAIM_WRITE_TEMP.match(path.name) or _WATERMARK_TEMP.match(
                    path.name
                ):
                    consider(path, int(written.group("pid")))
                elif _CLAIM_LINK_TEMP.match(path.name):
                    consider(path, None)

    env_dirs = {config_home()}
    if env_file := os.environ.get("BASECRADLE_ENV_FILE"):
        env_dirs.add(Path(env_file).expanduser().parent)
    for folder in sorted(env_dirs):
        for path in _entries(folder):
            if _ENV_TEMP.match(path.name):
                consider(path, None)

    for path in _mempalace_temps():
        consider(path, None, writable=os.access(path.parent, os.W_OK))

    return removed


def prune_orphaned_sign_ins(*, blocked: list[Path], now: float | None = None) -> list[Path]:
    """Remove each kept MCP sign-in that no server has used for `SIGN_IN_KEPT_FOR` (issue #1123).

    A kept sign-in's own age says when it was last renewed, not when it was last wanted, so the first
    sweep that finds one unused **marks** it, and the month runs from the mark, or from a renewal after
    it. A sweep that finds it used again takes the mark away, and so does one that cannot tell: a
    ``mcp/`` that is not there or cannot be listed, or a file in it that does not parse and may be the
    very one.
    """
    now = time.time() if now is None else now
    folder = config_home() / STATE_DIR
    entries = {path.name: path for path in _entries(folder)}
    if not entries:
        return []
    configs, rejected = load_mcp_configs_report()
    try:
        os.listdir(config_home() / "mcp")
        known = not rejected
    except OSError:
        known = False
    used = {config.oauth.state.name for config in configs if config.oauth}
    removed = []
    for name in sorted({_sign_in_of(entry) for entry in entries} - {None}):
        mark = entries.get(name + _UNUSED_SUFFIX)
        if not known or name in used:
            if mark is not None:
                _remove(mark, blocked=blocked)
            continue
        if mark is None:
            mark = folder / (name + _UNUSED_SUFFIX)
            try:
                mark.touch(mode=0o600)
            except OSError as error:
                _note_blocked(mark, error, blocked=blocked)
            continue
        try:
            since = mark.stat().st_mtime
            if name in entries:
                since = max(since, entries[name].stat().st_mtime)
        except OSError:
            continue  # gone already, or unreadable: nothing to decide
        if now - since < SIGN_IN_KEPT_FOR:
            continue
        # The mark goes last, so a refusal on the way leaves the month already counted.
        for path in (folder / name, folder / (name + STAGED_SUFFIX), mark):
            if path.name in entries and not _remove(path, blocked=blocked):
                break
            if path.name in entries:
                removed.append(path)
        else:
            _log.info("cleanup: removed the sign-in %s, unused by any MCP server", folder / name)
    return removed


def prune_shell_outputs(home: Path, *, blocked: list[Path], now: float | None = None) -> list[Path]:
    """Remove each long output the shell tool saved under ``home`` longer ago than it is kept for."""
    removed = []
    for path in expired_outputs(_entries(home / OUTPUT_DIRNAME), now=now):
        if _remove(path, blocked=blocked):
            removed.append(path)
            _log.info("cleanup: removed expired shell output %s", path)
    return removed


#: ``<fingerprint>.json``, and the two names that go with it.
_SIGN_IN = re.compile(
    rf"^([0-9a-f]{{64}}\.json)(?:{re.escape(STAGED_SUFFIX)}|{re.escape(_UNUSED_SUFFIX)})?$"
)


def _sign_in_of(entry: str) -> str | None:
    match = _SIGN_IN.match(entry)
    return match[1] if match else None


def _mempalace_temps() -> list[Path]:
    """The publisher's staged temps, in the directory it publishes to: upstream's, never ours.

    Asking can fail, and by the decision on issue #1026 it never fails the sweep: without MemPalace
    nothing was published through it, so there is nothing to look for; any other failure (a
    ``PermissionError`` from upstream's look at ``~/.mempalace``, a MemPalace older than its
    ``config_dir`` property) is named at WARNING and the pass skipped.
    """
    try:
        folder = cli_config_dir()
    except ImportError:
        return []  # MemPalace is not installed, so nothing was ever published through it
    except Exception as error:  # noqa: BLE001 - upstream's answer must never fail the sweep
        _log.warning(
            "cleanup: could not ask MemPalace where it reads its config (%s: %s), so its "
            "stranded temps are not looked for",
            type(error).__name__,
            error,
        )
        return []
    return [path for path in _entries(folder) if _MEMPALACE_TEMP.match(path.name)]


def _entries(folder: Path) -> list[Path]:
    """The entries of `folder`, or none — a missing or unreadable directory never stops the pass."""
    try:
        return list(folder.iterdir()) if folder.is_dir() else []
    except OSError as error:
        _log.warning("cleanup: could not list %s: %s", folder, error)
        return []


def _writer_alive(pid: int) -> bool:
    """Is the writer that stamped `pid` still running? A number no process can hold is not alive."""
    try:
        return _process_alive(pid)
    except (OverflowError, ValueError):
        return False  # `os.kill` rejects it outright: nothing by that pid can be writing


def classify(client: object, uuid: str) -> str:
    """Classify one timeline by a single ``timeline.get`` — the safety switch of the sweep.

    Returns one of ``"purge"`` / ``"keep"`` / ``"keep_forbidden"`` / ``"skip_transient"``.
    Only a clean 404 (``NotFoundError``) purges; **everything else keeps**, because the one
    failure mode that must never happen is reading a platform outage as a mass deletion.

    The except order matters: ``NotFoundError`` and ``ForbiddenError`` are siblings (both
    ``BaseCradleError``), and ``NotAViewerError`` is a ``ForbiddenError`` — so 404 first,
    403 next, then a broad catch-all that buckets every transient/unexpected error as
    *keep-and-retry-next-run*. ``BaseException`` (``KeyboardInterrupt``) is intentionally
    *not* caught, so an operator can still abort the sweep.
    """
    try:
        client.timelines.get(uuid)  # type: ignore[attr-defined]
    except NotFoundError:
        return "purge"
    except ForbiddenError:
        # The timeline exists; the agent was merely removed as a viewer. Keep its artifacts
        # (out of scope here — a possible follow-up), and log it so it is visible.
        return "keep_forbidden"
    except Exception:  # noqa: BLE001 — deliberately broad: any non-404 defaults to keep.
        # Connection / rate-limit / 5xx / generic BaseCradleError, or any unexpected error:
        # transient. Skip this UUID this run and retry next sweep. Never purge on doubt.
        return "skip_transient"
    return "keep"


def sweep(home: Path, client: object) -> SweepSummary:
    """Enumerate every referenced timeline, classify it, and purge only the confirmed-deleted.

    The whole GC: derive the artifact set from disk, ask the platform about each UUID once,
    and act on *only* a clean 404. Makes no provider/LLM call — the sole cost is one cheap
    ``timelines.get`` per referenced timeline.
    """
    artifacts = enumerate_artifacts(home)
    summary = SweepSummary()
    for uuid in sorted(artifacts):
        summary.checked += 1
        verdict = classify(client, uuid)
        if verdict == "purge":
            refused = purge(artifacts[uuid], blocked=summary.blocked)
            summary.purged += 1
            if not refused:
                _log.info("cleanup: purged artifacts for deleted timeline %s", uuid)
            # else `_remove` named every path it could not remove, at ERROR: saying "purged"
            # here as well would be the line an operator reads and believes.
        elif verdict == "keep_forbidden":
            summary.kept_forbidden += 1
            _log.info("cleanup: kept timeline %s (403 — exists, agent not a viewer)", uuid)
        elif verdict == "skip_transient":
            summary.skipped_transient += 1
            _log.warning("cleanup: skipped timeline %s this run (transient error)", uuid)
        else:
            summary.kept += 1
    summary.pruned_claims = prune_settled_claims(home, blocked=summary.blocked)
    summary.stranded_temps = len(prune_stranded_temps(home, blocked=summary.blocked))
    prune_orphaned_sign_ins(blocked=summary.blocked)
    prune_shell_outputs(home, blocked=summary.blocked)
    return summary


def purge_one(home: Path, uuid: str, *, blocked: list[Path]) -> list[Path]:
    """Unconditionally purge a single timeline's artifacts — the manual ``--timeline`` ops path.

    No ``timelines.get`` and no classify: the operator has asserted this timeline is gone, so
    its enumerated artifacts are removed outright. Returns the paths it **removed** — empty if
    the box held nothing for it, and short of what was enumerated if anything was refused, which
    goes to `blocked` and exits the run non-zero exactly as it does in a sweep. The encode-decode
    round-trip means the operator passes a *plain* UUID and it still matches the percent-encoded
    on-disk names.
    """
    paths = enumerate_artifacts(home).get(uuid, [])
    refused = set(purge(paths, blocked=blocked))
    return [path for path in paths if path not in refused]


def _resolve_home() -> Path:
    """``HARNESS_HOME`` or a clear error — the same var the wake persists every artifact under."""
    home = os.environ.get("HARNESS_HOME")
    if not home:
        raise ValueError(
            "Cleanup requires HARNESS_HOME — the directory where the agent's per-timeline "
            "artifacts (sessions, marks, seen, claims, breaker) persist."
        )
    return Path(home)


def main(argv: list[str] | None = None) -> int:
    """The ``basecradle-harness-cleanup`` entrypoint: GC deleted timelines' on-box artifacts.

    ``--sweep`` is the scheduled GC (and the first-run backfill); ``--timeline <uuid>`` is a
    manual one-off purge for ops. Exit 0 on success; non-zero on a hard config/auth failure, and
    non-zero on a run that could not remove something it decided to remove (issue #536) — the
    signal systemd turns into a failed unit and the NOC's unit-health reads already watch for.

    The two are deliberately the same exit code, because they are the same fact to whoever is
    paged: the cleanup did not happen. Which one it was is in the journal, where the hard failure
    carries the ``cleanup failed`` head and a refused path carries ``cleanup blocked``.
    """
    parser = argparse.ArgumentParser(
        prog="basecradle-harness-cleanup",
        description=(
            "Garbage-collect the on-box artifacts of deleted BaseCradle timelines under "
            "HARNESS_HOME. Memory (memory.db + the MemPalace palace) is never touched."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"basecradle-harness-cleanup {__version__}",
        help="print the installed basecradle-harness version, then exit.",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help=(
            "enumerate every referenced timeline, classify each via one timelines.get, and "
            "purge only those the platform 404s (confirmed deleted). The first run backfills "
            "already-deleted timelines. No model call."
        ),
    )
    parser.add_argument(
        "--timeline",
        metavar="UUID",
        help=(
            "manually purge a single timeline's artifacts unconditionally (no platform check) "
            "— an ops escape hatch. The scheduled path uses --sweep."
        ),
    )
    args = parser.parse_args(argv)

    if not args.sweep and not args.timeline:
        parser.error("one of --sweep or --timeline <uuid> is required")

    # Configure a stderr handler (systemd captures it) so the INFO summary is visible,
    # unless an embedding app already configured logging. Shared with the wake CLI, so both
    # default to INFO and honor HARNESS_LOG_LEVEL (raising it past INFO quiets the summary).
    _configure_logging()

    blocked: list[Path] = []
    try:
        home = _resolve_home()
        if args.timeline:
            purged = purge_one(home, args.timeline, blocked=blocked)
            _log.info(
                "cleanup: manually purged %d artifact path(s) for timeline %s",
                len(purged),
                args.timeline,
            )
        else:
            summary = sweep(home, _client_from_env())
            blocked = summary.blocked
            _log.info("%s", summary.line())
    except (BaseCradleError, OSError, ValueError, KeyError) as error:
        # A hard setup failure — no/expired credentials (`_client_from_env` or a mint),
        # an unreadable home — surfaces as a clean non-zero exit with a one-line message
        # for the NOC's journal, never a raw traceback. (Per-UUID platform errors during
        # the sweep are already absorbed by `classify` as transient-keep.)
        #
        # `OSError` is in that list because the promise in the sentence above was not true
        # without it (issue #536): the enumeration walks the artifact dirs with a bare
        # `iterdir`, so an unreadable one gave a traceback rather than the one-line
        # diagnosis, and `cleanup failed` — the head the journal is read for — never got
        # said. It is deliberately *not* the `cleanup blocked` path: that one names a
        # specific artifact the sandbox refused, while this is the whole run falling over.
        #
        # It goes through the logger as an ERROR as well as to stderr, for the same reason the
        # wake CLI's does (issue #272): a bare print is unleveled, so the sweep that never ran is
        # invisible to a severity filter — and a silently-failing sweep looks exactly like a
        # sweep with nothing to do.
        _log.error("%s %s", head("cleanup failed", RED), kv(error=str(error)))
        print(f"basecradle-harness-cleanup: {last_word(error)}", file=sys.stderr)
        return 1

    if blocked:
        # Every one of these was already logged at ERROR, by name. This last line is for
        # `systemctl status`, which shows the tail of the unit's output and is where an operator
        # looks first when the timer goes red.
        print(
            f"basecradle-harness-cleanup: could not remove {len(blocked)} path(s), "
            f"starting with {blocked[0]} — the write sandbox may be narrower than the sweep",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
