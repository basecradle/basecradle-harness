"""``basecradle-harness-scrub-palace`` — delete harness scaffolding from a mined palace.

The backward-facing half of the mining boundary (issue #438). `_mining` closes the paths by
which the harness's own composed text could reach a mining memory provider; this removes what
already got in, from a palace that was mined before the fix.

**Dry run is the default, and it is also the discovery pass.** With no ``--apply`` nothing is
deleted: every matching chunk is printed in full, grouped by the catalog class that matched,
so a human can read what is about to go. Two further lists — ``HELD`` and ``REVIEW`` — carry
what matched the catalog and is deleted by nothing; they are how a class of scaffolding nobody
has enumerated yet becomes visible. Anything scaffolding-shaped in ``REVIEW`` goes to review
and, if confirmed, into `_mining.catalog()` — then the dry run is repeated. It never becomes an
improvised delete.

**The unit of a scrub is the *source file*, never the drawer** (issue #444, founder hold
2026-08-30). `_mining.classify` decides what a chunk *is*, and it is exact-literal and sound at
that: a chunk qualifies only when every content-bearing line in it is a catalog literal. What it
cannot decide is what a chunk *came from* — because chunking can make a quoted scaffolding line
into a whole chunk, at which point "every content-bearing line is a catalog literal" is true of
genuine dialogue. That is the false-positive class @briggs found on his own palace: five chunks
classified for deletion, all five quote-lines sliced out of real conversations (three of them
@origin's own charter-draft lines, sent *to* him in a message). Nothing at the matcher level
divides them from real pollution — the exchange-file format quotes the **user half of every
exchange** with ``> ``, so pre-0.114.0 pollution riding the user slot arrived quote-prefixed too,
and the prefix cannot tell "the harness composed this" from "a person quoted it".

So the tool stops trying to divine intent and reads a structural fact instead: **a real
conversation mines sibling drawers, and a pure scaffolding artifact does not.** A source file is
scrubbable only when **every** drawer it mined classified `SCRUB` — unanimity. One sibling that
is a memory, is mixed, or cannot be classified at all holds the **whole** file: every one of its
matches is reported under ``HELD`` and deleted by nothing, drawer and file alike. A drawer whose
provenance was never recorded is held for the same reason — unanimity cannot be proven over
siblings that cannot be counted. The compaction-summary-of-a-brief artifact that motivated #438
is exactly the unanimous case, so true pollution still dies whole.

**The source file goes with the drawers, and that is not tidiness — it is the whole reason a
scrub holds.** `observe` writes each exchange as a file under ``<palace>/conversations/`` beside
the drawers it files, and a mine of that directory — which until 0.164.0 the observe itself ran
on every wake, and which ``mempalace mine`` still is — decides what to skip by asking whether the
file's drawers are still in the palace and *complete* (``palace.file_already_mined`` /
``prefetch_mined_set``, which omit a source whose surviving drawers are short of their recorded
``chunk_total``). Delete a drawer and leave its file, and the next mine re-files that file and
puts the scaffolding straight back. So a file that
lost a drawer is removed with it — only ever inside the palace's own ``conversations``
directory, never a path outside it. Unanimity makes that safe rather than dangerous, and the two
rules are the same rule read from both ends: a file is either scrubbed **whole** or not at all,
so an unlink can never drag a conversation that other drawers still remember, and a surviving
drawer is never orphaned of the file it was mined from.

**Run ``--apply`` with the agent's wakes held.** The dry run is a pure read and is safe at any
time; an apply deletes drawers and their mining input while a concurrent wake could be mining new
ones into the same palace. The harness takes no lock of its own here on purpose — the wake-lock
belongs to whatever is launching wakes (the NOC on the fleet), and a second, private lock that
only this command respects would read as a guarantee it cannot give.

**Which drawers it can read depends on which adapter the agent runs** (issue #1011), read from
``HARNESS_MEMORY_PROVIDER`` (`_memory_provider.configured_mempalace_name`):

- **Under ``mempalace-previous``** it reads the names the previous adapter files under — the
  absolute path of a conversation file — exactly as it always has (`PreviousReader`), and **holds
  every other name**: a drawer the new adapter filed (``basecradle:<timeline>:<item>:<piece>``), or
  any name that is not a path, is reported under ``HELD`` and never deleted or rewritten. That is
  the guard that makes a rollback safe: an agent set back after filing under the new adapter loses
  nothing to a scrub.
- **Under ``mempalace``** it reads both (`NamedReader`). A new name's unit is its exchange (every
  piece filed under the one ``basecradle:<timeline>:<item>`` stem), and ``--apply`` removes the
  exchange's record and then its drawers, or a rebuild would file it again; an exchange whose record
  is not yet fully filed is held. An old name is scrubbed only when its conversation file is found,
  in the palace's ``conversations`` directory or in the archive directory old files are moved to
  (``--archive``, else ``HARNESS_MEMPALACE_ARCHIVE``). A file found in neither holds its drawers: an
  old drawer is never deleted because its file is missing from the palace.

Nothing here writes to the palace on a dry run, and nothing here ever touches a drawer the
report did not name.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from basecradle_harness._exchange_records import (
    NAME_SCHEME,
    RecordStore,
    archive_dir,
    parse_name,
    records_dir,
)
from basecradle_harness._memory_provider import (
    _MEMPALACE_PREVIOUS,
    _palace_path,
    configured_mempalace_name,
)
from basecradle_harness._mempalace import (
    _CONVERSATIONS_WING,
    _REGISTRY_ROOM,
    PalaceRefused,
    _import,
)
from basecradle_harness._mining import Verdict, catalog, classify
from basecradle_harness._observability import (
    GREEN,
    RED,
    YELLOW,
    head,
    kv,
    last_word,
    log_handler,
)
from basecradle_harness._version import __version__

_log = logging.getLogger("basecradle_harness")

#: How many drawers one `collection.get` page reads. MemPalace's own bulk scans use 1000; a
#: palace is tens of thousands of drawers, and the whole point of paging is to never hold it all.
_PAGE = 1000

#: How many ids one `collection.delete` call carries. Deleting in pages for the same reason
#: reading does, and small enough that a backend with a statement-parameter ceiling is not the
#: thing that decides whether a scrub completes.
_DELETE_BATCH = 200

#: Why a scaffolding-matching chunk was held back: its own source file also mined drawers that
#: are not scaffolding, so the file is a real conversation and this chunk is a quotation inside
#: one. The count is the evidence a reviewer judges the hold on.
_HELD_SIBLINGS = "its source file also mined {others} drawer(s) that are not scaffolding"

#: Why a chunk with no recorded provenance is held: unanimity is a statement about a file's
#: *other* drawers, and a drawer that names no file has none that can be counted. Unproven is
#: held — the failure direction here is always "left alone".
_HELD_NO_SOURCE = "no source file recorded — its file's other drawers cannot be counted"

#: Why a chunk is held when its drawer is filed under a name the reader does not file under (issue
#: #1011): under ``mempalace-previous``, a name the new adapter wrote, or anything that is not a
#: path. The guard that makes a rollback safe: never deleted, never rewritten.
_HELD_UNRECOGNISED = "its drawer is filed under a name this adapter does not file under"

#: Why an old-name chunk is held under ``mempalace``: its conversation file is in neither place it
#: can be. Deleting a drawer because its file is missing would be deleting on no evidence.
_HELD_MISSING = (
    "its conversation file is in neither the palace's conversations directory nor the archive"
)

#: Why a new-name chunk is held: its exchange's record says it is not yet fully filed, so a piece of
#: it can still arrive, and unanimity over the pieces filed so far is not unanimity over the exchange.
_HELD_UNFILED = "its exchange is not yet fully filed, so not every piece of it can be counted"


class PreviousReader:
    """How a drawer's unit is read under ``mempalace-previous``: its conversation file, by path.

    Exactly the reading this tool has always made (`_file_of`, issue #606), with one guard (issue
    #1011): a source that is not an absolute path is no name the previous adapter or MemPalace's
    miner ever wrote, so it has no unit, and its chunk is held. Removal is the unlink this tool has
    always made, inside this palace's own ``conversations`` directory only.
    """

    def __init__(self, palace: Path) -> None:
        self.palace = palace
        self.conversations = palace / _CONVERSATIONS_WING

    def unit(self, source: str | None) -> str | None:
        if not source or not os.path.isabs(source):
            return None
        return _file_of(source, self.conversations)

    def held(self, source: str | None) -> str:
        return _HELD_NO_SOURCE if not source else _HELD_UNRECOGNISED

    def remove(self, unit: str) -> bool:
        """Unlink the conversation file ``unit`` names, if it lies inside this palace's own dir."""
        return _unlink_inside(Path(unit), (self.conversations,))


class NamedReader:
    """How a drawer's unit is read under ``mempalace``: an exchange, or a found conversation file.

    A new name (``basecradle:<timeline>:<item>:<piece>``) belongs to its exchange, keyed by its stem,
    held while the exchange's record is unfiled. An old name (a path in a ``conversations``
    directory) belongs to its conversation file where that file is now: this palace's
    ``conversations`` directory, else ``archive``; found in neither, it has no unit and is held.
    Anything else is held as unrecognised.
    """

    def __init__(self, palace: Path, records: RecordStore, archive: Path | None = None) -> None:
        self.palace = palace
        self.conversations = palace / _CONVERSATIONS_WING
        self.records = records
        self.archive = archive

    def unit(self, source: str | None) -> str | None:
        parsed = parse_name(source)
        if parsed is not None:
            if self.records.is_unfiled(parsed.timeline, parsed.id):
                return None
            return f"{NAME_SCHEME}:{parsed.timeline}:{parsed.id}"
        located = self._located(source)
        return None if located is None else str(located)

    def held(self, source: str | None) -> str:
        if not source:
            return _HELD_NO_SOURCE
        if parse_name(source) is not None:
            return _HELD_UNFILED
        if _old_name(source):
            return _HELD_MISSING
        return _HELD_UNRECOGNISED

    def remove(self, unit: str) -> bool:
        """Remove the exchange's record, or unlink the found conversation file."""
        parsed = parse_name(f"{unit}:1")
        if parsed is not None:
            return self.records.remove(parsed.timeline, parsed.id)
        roots = (self.conversations,) + ((self.archive,) if self.archive else ())
        return _unlink_inside(Path(unit), roots)

    def _located(self, source: str | None) -> Path | None:
        if not _old_name(source):
            return None
        name = Path(source).name
        for folder in (self.conversations, self.archive):
            if folder is not None and _regular_file(folder / name):
                return folder / name
        return None


def _old_name(source: str | None) -> bool:
    """Whether ``source`` is a name the previous adapter wrote: a path in a conversations dir."""
    return (
        bool(source) and os.path.isabs(source) and Path(source).parent.name == _CONVERSATIONS_WING
    )


def _regular_file(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _unlink_inside(path: Path, roots: tuple[Path, ...]) -> bool:
    """Unlink ``path`` when it resolves directly inside one of ``roots``; ``True`` if it went.

    A resolved-path containment test, never a string prefix: the path came out of a metadata
    field, and a scrub must not be able to delete something elsewhere on the box because a drawer's
    provenance said so.
    """
    try:
        resolved = path.resolve()
    except OSError:  # pragma: no cover - a path that cannot even be resolved is not ours
        return False
    allowed = {root.resolve() for root in roots}
    if resolved in allowed or not any(root in resolved.parents for root in allowed):
        return False
    try:
        resolved.unlink()
    except FileNotFoundError:
        return False  # already gone: another pass, or an operator's own cleanup. Not a failure.
    except OSError as error:
        # Loud, and not fatal: the drawers still go, and a file the next mine re-files is a
        # re-pollution the next scrub catches. Silence here would leave it invisible.
        _log.warning("scrub %s", kv(op="unlink", path=str(path), error=str(error)))
        return False
    return True


@dataclass
class Finding:
    """One classified chunk: what it is, where it came from, and what it says."""

    drawer_id: str
    verdict: Verdict
    classes: tuple[str, ...]
    text: str
    source_file: str | None
    #: Why this match is not being scrubbed, when it is not. ``None`` on a scrubbable finding.
    held: str | None = None


@dataclass
class Report:
    """What one pass over a palace found — the dry run's whole output, and `apply`'s input."""

    palace: Path
    total: int = 0
    #: Matches from a **unanimous** source file — every drawer that file mined is scaffolding.
    #: The only list `apply` ever acts on, and the invariant `_blocked` re-checks at the delete.
    scrub: list[Finding] = field(default_factory=list)
    #: Matches whose source file also mined something that is not scaffolding (or whose file is
    #: unknown). Deleted by nothing, on any invocation.
    held: list[Finding] = field(default_factory=list)
    review: list[Finding] = field(default_factory=list)
    #: How each drawer's unit was read (`PreviousReader` or `NamedReader`); `apply` reads the same.
    reader: PreviousReader | NamedReader | None = None

    def __post_init__(self) -> None:
        if self.reader is None:
            self.reader = PreviousReader(self.palace)

    @property
    def kept(self) -> int:
        """Chunks no catalog class matched at all — the ordinary memories."""
        return self.total - len(self.scrub) - len(self.held) - len(self.review)


def scan(collection, palace: Path, reader: PreviousReader | NamedReader | None = None) -> Report:
    """Classify every drawer in the palace, then decide per *file* what may go.

    Reads documents and metadata only — no embeddings, no query, no write. Two passes, and the
    second one is the whole of #444: the first classifies each drawer and tallies, per source
    file, how many drawers it mined and how many of those were scaffolding; the second keeps a
    match in `Report.scrub` only when those two counts are equal. Everything else — a file with
    a real, mixed, or unclassifiable sibling, and any drawer with no provenance at all — is
    moved to `Report.held` carrying the reason.

    The tally counts a drawer with an **empty** document toward its file's total and never
    toward its scaffolding count, so a degenerate drawer holds its file rather than voting to
    delete it. That is the conservative direction and it costs nothing: an unprovable file is
    reported, not scrubbed.

    It keys on the file a drawer was mined from (`_file_of`), and that is a string operation,
    never a syscall per drawer. Within one location the key is the ``source_file`` string exactly
    as written. **Across a home rename it is not** (issue #606): MemPalace records an absolute
    path, so a palace that moved holds drawers filed under the old home and, once a wake has run,
    registry rows filed under the new one, all for the same file. Keyed by the raw string, those
    are separate "files": the old one passes unanimity alone, its drawers are deleted, and the
    unlink finds nothing at the old path, leaving the file for the next mine to re-file. So a
    conversation file is identified by its name in *this* palace's ``conversations`` directory,
    whatever home it was filed under. (`apply` still resolves before it unlinks; there the
    question is containment, not identity.)

    **Registry rows take no part.** MemPalace's ``[registry] <path>`` rows (`_REGISTRY_ROOM`) are
    its bookkeeping, not memories. Counted, the one a relocated file gets at its new path would
    be a non-scaffolding "sibling" and would hold every relocated file forever. They are neither
    classified nor counted, and nothing here deletes them.
    """
    report = Report(palace=palace, reader=reader)
    unit_of = report.reader.unit
    findings: list[Finding] = []
    #: ``source_file -> drawers mined from it`` and ``-> those that classified SCRUB``.
    mined: dict[str, int] = {}
    scaffolding: dict[str, int] = {}
    offset = 0
    while True:
        page = collection.get(limit=_PAGE, offset=offset, include=["documents", "metadatas"])
        ids = list(page.ids or [])
        if not ids:
            break
        documents = list(page.documents or [])
        metadatas = list(page.metadatas or [])
        for index, drawer_id in enumerate(ids):
            report.total += 1
            text = documents[index] if index < len(documents) else None
            meta = (metadatas[index] if index < len(metadatas) else None) or {}
            if meta.get("room") == _REGISTRY_ROOM:
                continue
            source = meta.get("source_file") or None
            file = unit_of(source)
            if file:
                mined[file] = mined.get(file, 0) + 1
            if not text:
                continue
            verdict, classes = classify(text)
            if verdict is Verdict.KEEP:
                continue
            if verdict is Verdict.SCRUB and file:
                scaffolding[file] = scaffolding.get(file, 0) + 1
            findings.append(
                Finding(
                    drawer_id=drawer_id,
                    verdict=verdict,
                    classes=classes,
                    text=text,
                    source_file=source,
                )
            )
        offset += len(ids)
    for finding in findings:
        if finding.verdict is Verdict.REVIEW:
            report.review.append(finding)
            continue
        file = unit_of(finding.source_file)
        if file is None:
            report.held.append(replace(finding, held=report.reader.held(finding.source_file)))
            continue
        others = mined.get(file, 0) - scaffolding.get(file, 0)
        if others:
            report.held.append(replace(finding, held=_HELD_SIBLINGS.format(others=others)))
        else:
            report.scrub.append(finding)
    return report


def apply(collection, report: Report) -> tuple[int, int]:
    """Delete exactly the drawers the report put in `scrub`, and the convo files they came from.

    Returns ``(drawers deleted, source files removed)``. Nothing in `held` or `review` is
    touched, on any invocation — a chunk holding real content is a memory whatever else is
    stapled to it, and a chunk whose file holds one is a quotation inside a conversation.

    **Both the unlink and the delete are gated on `_blocked` at the point of action**, not only
    by the classification `scan` already did. The founder's condition (issue #444) is about what
    the tool *does*, and a rule enforced only in the classifier is a rule the delete site does
    not have; re-reading the report costs one pass and makes the guarantee structural for any
    report, however it was built.

    A source file is removed only when it lies inside this palace's own ``conversations``
    directory (or, under ``mempalace``, the archive directory). The check is a resolved-path
    containment test, not a string prefix: the path came out of a metadata field, and a scrub must
    not be able to delete something elsewhere on the box because a drawer's provenance said so
    (`_unlink_inside`). A new-name exchange's unit is its record (`NamedReader.remove`), removed
    first for the same reason a file is: the record is what a rebuild would file it again from.

    **Files first, drawers second, and the order is the crash behavior.** A scrub that dies
    part-way through leaves the palace in one of two states, and only one of them is safe: unlink
    first, and the worst case is scaffolding drawers still in the palace with no file left to
    re-mine them from — exactly the status quo, which the next run finishes. Delete first, and the
    worst case is drawers gone with their files still on disk, which the next mine re-files,
    putting the scaffolding back. A file left orphaned of its drawers costs nothing (nothing reads
    it but the miner, which now skips it); a drawer left orphaned of its file costs a re-mine.
    """
    blocked = _blocked(report)
    reader = report.reader
    # Each finding's unit is read once, here, before anything is removed: a named reader finds an
    # old file by its presence, so a reading after the unlink would lose it. A unit that is ``None``
    # now (an exchange whose record gained an unfiled marker since the scan) keeps its drawers too.
    units = {finding.drawer_id: reader.unit(finding.source_file) for finding in report.scrub}
    removed = 0
    for unit in dict.fromkeys(u for u in units.values() if u is not None and u not in blocked):
        if reader.remove(unit):
            removed += 1
    ids = [
        drawer_id for drawer_id, unit in units.items() if unit is not None and unit not in blocked
    ]
    for start in range(0, len(ids), _DELETE_BATCH):
        collection.delete(ids=ids[start : start + _DELETE_BATCH])
    return len(ids), removed


def _blocked(report: Report) -> frozenset[str]:
    """Every file the *report itself* shows mined something this scrub may not delete.

    Keyed by `_file_of`, the same identity `scan` counts by, so a drawer filed under a home the
    palace has since moved from blocks the same file as one filed under the current home.

    `scan` already keeps such a file's matches out of `scrub`, so on a report it built this set
    never intersects what `apply` is about to touch. It is computed again anyway: this is the
    one place the founder's condition — *never delete a chunk from, or unlink, a file that also
    mined non-scrubbable drawers* — can be stated as something the code checks rather than
    something the classifier promised.

    It is a backstop and not the rule, and the reason is worth naming: a report carries only
    *matches*, so a file held by an ordinary `KEEP` sibling is invisible here. That case is
    `scan`'s tally alone, which is why the tally is the primary enforcement and this is the
    second line.
    """
    unit_of = report.reader.unit
    files = (unit_of(finding.source_file) for finding in (*report.held, *report.review))
    return frozenset(file for file in files if file)


def _file_of(source: str | None, conversations: Path) -> str | None:
    """The file a drawer was mined from, as it is named in *this* palace (issue #606).

    MemPalace records ``source_file`` as the absolute path the file had when it was mined, so a
    palace whose home was renamed holds paths under a home that no longer exists. The adapter
    writes every exchange file directly into ``<palace>/conversations/`` under a unique name, so
    a recorded path whose directory is a ``conversations`` directory names the file of that name
    in this palace's ``conversations`` directory, wherever the palace lived when it was filed.
    Any other path is returned unchanged, exactly as before, and `_convo_files` unlinks it only if
    it already lies inside this palace's ``conversations`` directory.

    String work only, with no filesystem call: `scan` runs it on every drawer. Where the answer
    becomes an unlink, `_convo_files` resolves it and tests containment.
    """
    if not source:
        return None
    path = Path(source)
    if path.parent.name == _CONVERSATIONS_WING:
        return str(conversations / path.name)
    return source


# --- rendering ---------------------------------------------------------------


def render(report: Report, *, applied: bool) -> str:
    """The report a human reads before approving an apply — every match, in full.

    Full text and not an excerpt, deliberately: this is the artifact a capital review gates the
    apply on, and an elided chunk is one nobody can actually judge. The catalog's `why` for each
    class is printed once, at the top, so a reviewer does not have to open this repo to know what
    each finding is claiming to be.

    ``HELD`` is its own section rather than a note inside ``REVIEW`` because the two say
    different things: a review finding mixes scaffolding with content *in one chunk* and is a
    prompt to extend the catalog; a held finding is pure catalog text whose **file** is a real
    conversation, which makes it a quotation. Folding them together would hide exactly the class
    issue #444 exists to make visible.
    """
    reasons = {entry.name: entry.why for entry in catalog()}
    lines = [f"palace: {report.palace}", f"drawers: {report.total}", ""]
    lines += _section(
        "SCRUB",
        (
            "harness scaffolding — every drawer these files mined matched the catalog"
            + (". DELETED." if applied else ". Deleted by --apply.")
        ),
        report.scrub,
        reasons,
    )
    lines += _section(
        "HELD",
        "catalog text inside a file that also mined real drawers — never deleted, file and all",
        report.held,
        reasons,
    )
    lines += _section(
        "REVIEW",
        "scaffolding beside real content — never deleted; read these and extend the catalog",
        report.review,
        reasons,
    )
    lines.append(
        "summary: "
        + kv(
            scrub=len(report.scrub),
            held_files=len(report.held),
            review=len(report.review),
            keep=report.kept,
            total=report.total,
            mode="apply" if applied else "dry-run",
        )
    )
    if not applied:
        lines.append("Nothing was deleted. Re-run with --apply to delete the SCRUB list.")
    return "\n".join(lines)


def _section(
    title: str, subtitle: str, findings: list[Finding], reasons: dict[str, str]
) -> list[str]:
    """One titled block of findings, or a one-line "none" when there are none."""
    lines = [f"{title} — {len(findings)} chunk(s): {subtitle}"]
    if not findings:
        return [*lines, "  (none)", ""]
    for name in sorted({name for finding in findings for name in finding.classes}):
        lines.append(f"  · {name}: {reasons.get(name, '')}")
    lines.append("")
    for finding in findings:
        lines.append(f"  [{'+'.join(finding.classes)}] {finding.drawer_id}")
        if finding.source_file:
            lines.append(f"    source: {finding.source_file}")
        if finding.held:
            lines.append(f"    held: {finding.held}")
        lines += [f"    | {line}" for line in finding.text.splitlines() or [""]]
        lines.append("")
    return lines


# --- the CLI -----------------------------------------------------------------


def open_palace(palace: Path):
    """The palace's drawer collection, or a `ValueError` naming what is wrong.

    ``create=False``, always: this command exists to read and prune an existing palace, and a
    typo in ``--palace`` must not scaffold an empty one and report a clean bill of health on it.

    Every way MemPalace can refuse to open one becomes a `ValueError` carrying the vendor's own
    exception type and message. It is caught broadly on purpose: the refusals are backend-specific
    classes (`CollectionNotInitializedError`, an embedder-identity mismatch, a backend the palace
    was not written with) living inside an *optional extra* this module cannot import to name, and
    the operator running this on a box needs the wrong-path case to read as one line, not as a
    traceback ending in a class they have never heard of. Nothing is swallowed — the vendor's text
    rides inside, which is the same relay-the-verdict-verbatim stance the harness takes with a
    provider error.
    """
    if not palace.is_dir():
        raise ValueError(f"no palace at {palace} — pass --palace, or set MEMPALACE_PALACE_PATH")
    try:
        return _import("palace").get_collection(str(palace), create=False)
    except (ImportError, PalaceRefused):
        raise  # `_import`'s own message already says what is wrong and how to fix it
    except Exception as error:  # a vendor refusal of any class — relayed, never swallowed
        raise ValueError(
            f"could not open the palace at {palace} — {type(error).__name__}: {error}. "
            "Is this the agent's palace directory, and was it ever mined?"
        ) from error


def resolve_palace(explicit: str | None) -> Path:
    """``--palace`` → the same resolution a wake uses (`MEMPALACE_PALACE_PATH`, `$HARNESS_HOME`).

    Deliberately the adapter's own function and not a second copy of its rules: a scrub that
    resolved the palace differently from the agent would faithfully report on the wrong mind.
    """
    if explicit:
        return Path(os.path.abspath(os.path.expanduser(explicit)))
    home = os.environ.get("HARNESS_HOME")
    return _palace_path(home)


def reader_for(palace: Path, archive: str | None = None) -> PreviousReader | NamedReader:
    """The reader the agent's adapter calls for (issue #1011): `PreviousReader` under
    ``mempalace-previous``, else `NamedReader` over this palace's records and the archive."""
    if configured_mempalace_name() == _MEMPALACE_PREVIOUS:
        return PreviousReader(palace)
    return NamedReader(palace, RecordStore(records_dir(palace)), archive_dir(archive))


def main(argv: list[str] | None = None) -> int:
    """The ``basecradle-harness-scrub-palace`` entrypoint. Exit 0 on success, 1 on a bad palace."""
    parser = argparse.ArgumentParser(
        prog="basecradle-harness-scrub-palace",
        description=(
            "Find (and with --apply, delete) harness-composed scaffolding mined into a MemPalace "
            "palace before the mining boundary was enforced. Dry run by default."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"basecradle-harness-scrub-palace {__version__}",
        help="print the installed basecradle-harness version, then exit.",
    )
    parser.add_argument(
        "--palace",
        metavar="DIR",
        help=(
            "the palace directory to operate on. Defaults to the one this agent would bind: "
            "MEMPALACE_PALACE_PATH, else $HARNESS_HOME/mempalace."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help=(
            "delete exactly the chunks the dry run reports under SCRUB, and the conversation "
            "files they were mined from (so a later mine cannot re-file them). HELD and REVIEW "
            "findings are never deleted. Run this with the agent's wakes held."
        ),
    )
    parser.add_argument(
        "--archive",
        metavar="DIR",
        help=(
            "under HARNESS_MEMORY_PROVIDER=mempalace: the directory old conversation files were "
            "moved to, searched after the palace's conversations directory. Defaults to "
            "HARNESS_MEMPALACE_ARCHIVE. Ignored under mempalace-previous."
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, handlers=[log_handler("%(message)s", sys.stderr)])
    try:
        palace = resolve_palace(args.palace)
        collection = open_palace(palace)
        report = scan(collection, palace, reader_for(palace, args.archive))
        deleted = removed = 0
        if args.apply and report.scrub:
            deleted, removed = apply(collection, report)
        print(render(report, applied=args.apply))
        colour = RED if report.scrub else GREEN
        _log.info(
            "%s %s",
            head("palace scrub", colour if args.apply else YELLOW),
            kv(
                palace=str(palace),
                mode="apply" if args.apply else "dry-run",
                drawers=report.total,
                scrub=len(report.scrub),
                held_files=len(report.held),
                review=len(report.review),
                deleted=deleted if args.apply else None,
                files_removed=removed if args.apply else None,
                after=report.total - deleted,
            ),
        )
    except (ValueError, ImportError) as error:
        _log.error("%s %s", head("palace scrub failed", RED), kv(error=str(error)))
        print(f"basecradle-harness-scrub-palace: {last_word(error)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
