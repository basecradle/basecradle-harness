"""Run a shell command: full command-line access as the agent's OS user.

The unlocked-profile counterpart to two tools an agent otherwise lacks or is fenced
away from. Where `code_execution` runs Python **in the vendor's own sandbox** and never
on the harness's box (issue #172), and `web_fetch` is a read-only HTTP GET behind an
SSRF fence, `shell` runs a **model-authored command line directly on the box**, as the
OS user the harness process runs as. It is the unguarded, human-equivalent version of
both: it can execute code locally (``python3 -c "…"``, run a ``.py`` or other script,
``pip install``, any interpreter present) **and** make arbitrary outbound network calls
(``curl``/``wget`` to any URL, method, and headers, with any credential the agent can
read from its environment).

Security model — the OS user's Unix permissions are the whole boundary
----------------------------------------------------------------------
There is **no per-command confirmation, no allow/deny-list, no fencing**. Commands run
as the agent's OS user, and *that user's Unix permissions are the sandbox* — exactly
what a human with an SSH shell on that account could do, no more and no less. That is
BaseCradle's human–AI parity applied to a shell: the AI peer gets the same terminal a
human peer would. The consequences, all intended and accepted:

- The agent can read its own env and secrets, and **read and modify its own harness
  code and its own guards** — anything its OS user can. This tool adds no fence of its
  own; the OS-user boundary *is* the fence.
- **This tool's safety rests entirely on the OS user being unprivileged** — no ``sudo``,
  not in ``docker``/``wheel``, not root. That is a *provisioning/deploy* invariant the
  box and the NOC verify before this tool is enabled, **not** something this tool can
  fully enforce. **Never wire this onto a privileged account.** As an in-process backstop
  for the catastrophic case (constitution Operational Baselines, basecradle#404), the
  tool *does* self-defend against the worst of these: it **refuses to load or run as
  root** (``euid == 0``) — fail-closed and surfaced (`load_refusal`, `_running_as_root`,
  issue #253). The narrower sudo/group checks stay at the NOC preflight, which has the
  box context; this is euid 0 only.
- It runs **model-authored commands locally on the box** — a deliberate opt-out of the
  safe-default property that the shipped Harness executes no model code on its boxes
  (issue #172). That property is a safe-*default* (the locked profile), not an absolute;
  the unlocked profile is exactly where an operator opts out of it, and this tool is
  that opt-out — not a violation of #172.

Two gates, both required
------------------------
This is the one tool in the kit that needs **both** safety gates to clear, so a single
oversight can never arm it:

- It declares ``requires = {SHELL}``, so the shipped **locked** policy refuses it
  (`_apply_safe_policy` filters it out and surfaces the refusal in the Turn-0 brief). It
  survives only under `Policy.unlocked()`.
- Its plugin is ``opt_in`` (`_defaults/tools/shell.py`): off by default on every
  provider and dropped from the packaged fallback, so it loads only when an operator
  deliberately drops it into an agent's ``tools/`` overlay.

Implementation notes
--------------------
- **POSIX** — runs the command through ``/bin/bash -lc`` (a login shell, so the profile
  is sourced, matching a human's terminal). On a host without a POSIX ``/bin/bash`` the
  tool returns a clean "couldn't start a shell" error rather than crashing.
- **Only the harness's own commands are on ``PATH``, first** (issue #969) — a directory of
  links to its console scripts and ``mempalace``, and nothing else, goes in front, and the
  environment the harness runs from (its ``python3``, its ``pip``, every dependency's script)
  is taken **off**, both in the child's environment and again in a one-line prelude ahead of
  the command, because a login shell sources a profile that may assign ``PATH`` outright. So
  ``mempalace status`` works by bare name (issue #409) while ``pip install`` never lands in
  the harness. See `_venv` for the decision, and why it is derived from the running
  interpreter rather than configured.
- **Never killed for its output** (issue #1037) — a background thread reads until the command
  closes its output, however much that is, so the timeout is the only thing that stops a runaway
  (``yes``, ``cat /dev/zero``) and a command that exits by itself always reports its exit code. A
  timed-out command is killed by its **process group** (`start_new_session=True`), so its children
  die with it — not just ``bash``.
- **Bounded in memory, whole on disk** — past `MAX_OUTPUT` the result is the start and the end
  around one marker, and the bytes go to a file as they arrive (`_Output`), never into a growing
  buffer. The file is the agent's own: nothing in it is redacted or scanned.
- **Stateless (v1)** — each call is a fresh shell, so cwd, environment, and shell
  functions do **not** persist across calls (cwd defaults to ``workdir`` or the OS user's
  home each time). Persistent cwd is a possible later enhancement, not v1.
"""

from __future__ import annotations

import codecs
import io
import locale
import os
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from basecradle_harness._memory import DEFAULT_DIRNAME
from basecradle_harness._observability import tool_cut, tool_failed
from basecradle_harness._policy import SHELL
from basecradle_harness._tools import Tool
from basecradle_harness._venv import path_preamble, spawn_env

# The default per-call timeout (seconds), and the hard ceiling a caller cannot exceed.
# A command past its timeout is killed; the ceiling stops the model from disabling the
# guard by asking for an enormous timeout.
DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600

# The largest command output (characters) handed back to the model. A longer one is shown as its
# start and its end around one marker that says what was left out and where the whole of it is.
MAX_OUTPUT = 30_000

# How much of `MAX_OUTPUT` goes to the start, in percent; the end gets the rest. The end gets more
# because that is where a command says how it went (the error it died on, the summary line), and the
# start gets a real share because a build's first error is the one that caused the others. Hermes
# splits its terminal output the same way.
HEAD_PERCENT = 40

# The most (bytes) of one command's output that is saved to a file. A runaway writes until its
# timeout, so without this it would fill the disk. Claude Code and OpenClaw both stop here too.
MAX_SAVED = 64 * 1024 * 1024

# Where a long output is saved when the agent's home has no `~/scratch`, and how long (seconds) it is
# kept there. `~/scratch` has its own expiry; nothing expires this directory, so the harness does: the
# tool at every command, and `basecradle-harness-cleanup --sweep`, which reaches an agent that has
# stopped running commands.
OUTPUT_DIRNAME = "shell-output"
OUTPUT_KEPT_DAYS = 7

# A saved output's name: `shell-output-<UTC time>-<random>.txt`. The expiry removes nothing else.
_SAVED_NAME = re.compile(r"^shell-output-\d{8}T\d{6}Z-\w+\.txt$")

# How long (seconds) to wait after killing a command's process group while draining its
# output / reaping it. Bounds the rare case of a detached grandchild that escaped the
# group and still holds the stdout pipe open, so nothing can hang the agent's turn.
DRAIN_TIMEOUT = 10

# The in-process privilege backstop (constitution Operational Baselines, basecradle#404;
# issue #253). This tool's *entire* safety model is that the OS user is unprivileged (see
# the module docstring): as root, "the OS user's Unix permissions are the sandbox" ceases
# to bound anything — a root shell is the whole machine, not one account. The primary guard
# is the NOC's enablement preflight, which checks the account (sudo, group membership, root)
# with the box context this process lacks *before* activation; this is the last-ditch, fail-
# closed backstop for the catastrophic case that the tool is ever wired onto a privileged
# account anyway. Deliberately narrow — **euid 0 only**: reliable in-process sudo/group
# detection is not worth the complexity, and that fuller check stays at the preflight layer.
_ROOT_REFUSAL = (
    "the shell tool refuses to run as root — it is designed for an unprivileged OS user, and "
    "a root shell would expose the whole machine rather than one account. Run the agent as a "
    "non-root user (see the constitution's Operational Baselines)."
)


def _running_as_root() -> bool:
    """True iff this process's effective UID is 0 (root), on a host that has the concept.

    ``os.geteuid`` is POSIX-only (it does not exist on Windows), so it is probed with
    ``hasattr`` first: a host with no ``geteuid`` has no Unix root to detect and reads as
    not-root — the shell tool runs ``/bin/bash`` and is POSIX-oriented anyway, so the
    backstop it guards is a POSIX concept. The check is cheap, so it is re-read at each
    load and each call rather than cached — euid does not change under us, but a fresh read
    costs nothing and keeps the two enforcement points honest.
    """
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _with_path(command: str) -> str:
    """The model's command, preceded by the one-line prelude that applies the ``PATH`` contract.

    Spliced in *ahead* of the command rather than left to the inherited environment because
    ``-lc`` sources the profile first, and a profile that assigns ``PATH`` outright would discard
    the inherited one and put the profile's own entries ahead (see `_venv.path_preamble`). The
    prelude is one line, so a shell error message's line number is the command's own plus one;
    nothing else about the command changes, and with nothing to remove or add it contributes no
    line at all.
    """
    preamble = path_preamble()
    return f"{preamble}\n{command}" if preamble else command


class ShellTool(Tool):
    """Run a shell command as the agent's OS user; return its output and exit code.

    Dangerous by construction: it declares ``requires = {SHELL}`` (refused by the locked
    profile) and ships opt-in. See the module docstring for the OS-user security model
    and the unprivileged-account requirement that this tool cannot enforce for itself.

    Args:
        workdir: The default directory commands run in when a call gives none. ``None``
            (the default) resolves to the OS user's home directory at call time.
        default_timeout: The per-call timeout (seconds) used when a call omits one.
            Clamped into ``[1, max_timeout]`` so a misconfiguration cannot disable the
            guard or make every command read as instantly timed-out.
        max_timeout: The hard ceiling a caller-supplied timeout is clamped to.
        max_output: The most characters of output shown in the result. A longer output is cut
            in the middle and saved whole to a file.
        drain_timeout: How long to wait when draining/reaping a killed command.
    """

    name = "shell"
    description = (
        "Run a shell command as your OS user and get back its combined stdout+stderr and "
        "exit code. This is a real, unrestricted shell — the same access a human with a "
        "terminal on this account has. Two first-class uses: (1) execute code locally — "
        "'python3 -c \"…\"', run a .py or other script, 'pip install', any interpreter on "
        "the box; (2) make arbitrary outbound network calls — 'curl'/'wget' to any URL, "
        "method, and headers, with any credential you can read from your environment. Full "
        "shell syntax works (pipes, redirects, '&&', globs). There is no TTY, so "
        "interactive programs (vim, top, an ssh password prompt) will not work — pass "
        "everything on the command line. Each call is a fresh shell: the working directory "
        "and environment do NOT carry over between calls. A command is never stopped for how "
        "much it prints, only by its timeout. Long output is cut in the middle: you get its "
        "start and its end, and the full text is saved to a file whose path is in the result. "
        "So piping through 'head' or 'tail' only to shorten the output is unnecessary."
    )
    parameters = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The command line to run, e.g. 'ls -la' or 'python3 script.py'.",
            },
            "timeout": {
                "type": "integer",
                "description": (
                    f"Seconds to allow before the command is killed "
                    f"(default {DEFAULT_TIMEOUT}, max {MAX_TIMEOUT})."
                ),
            },
            "workdir": {
                "type": "string",
                "description": "Directory to run the command in (default: your home directory).",
            },
        },
        "required": ["command"],
    }
    requires = frozenset({SHELL})

    def __init__(
        self,
        *,
        workdir: str | None = None,
        default_timeout: int = DEFAULT_TIMEOUT,
        max_timeout: int = MAX_TIMEOUT,
        max_output: int = MAX_OUTPUT,
        drain_timeout: int = DRAIN_TIMEOUT,
    ) -> None:
        self._workdir = workdir
        # Clamp the operator-set knobs so a misconfiguration can never weaken the guard:
        # the default timeout must be a real, positive value no larger than the ceiling.
        self._max_timeout = max(1, max_timeout)
        self._default_timeout = max(1, min(default_timeout, self._max_timeout))
        self._max_output = max(1, max_output)
        self._drain_timeout = max(1, drain_timeout)

    def load_refusal(self) -> str | None:
        """Refuse to load when running as root — the in-process privilege backstop.

        Reporting a reason here makes `ToolRegistry.register` refuse the tool (raising)
        and the env-resolution path (`_apply_safe_policy`) drop and surface it, so a
        root-run agent never even sees a shell — fail-closed, consistent with the policy
        gate (issue #253). `run` re-checks the same condition as defense-in-depth for a
        tool constructed and called directly, bypassing the registry. See `_ROOT_REFUSAL`.
        """
        return _ROOT_REFUSAL if _running_as_root() else None

    def run(
        self,
        command: str | None = None,
        timeout: int | None = None,
        workdir: str | None = None,
    ) -> str:
        """Run `command` in a fresh login shell; return its output and exit code.

        A non-zero exit is *reported* (in the ``[exit code: N]`` footer), never raised —
        a failing command is a normal result the model reads and reacts to, not a tool
        error. A command that outruns its timeout is killed by its process group (children
        included) and reported as such. One that writes more than the output cap runs on like
        any other; its result is the start and the end of the output, and the file that holds all
        of it (``outcome=ok cut_at=<cap>``).
        """
        # Defense-in-depth privilege backstop: even a tool constructed and invoked
        # directly (bypassing the registry's load-time refusal) must never hand the
        # model a root shell. See `load_refusal` / `_ROOT_REFUSAL` (issue #253).
        if _running_as_root():
            return tool_failed(f"Error: {_ROOT_REFUSAL}", reason="config:running_as_root")
        if not command or not command.strip():
            return tool_failed(
                "Error: 'shell' needs a 'command' to run.", reason="invalid_arguments"
            )

        cwd = workdir or self._workdir or os.path.expanduser("~")
        if not os.path.isdir(cwd):
            return tool_failed(
                f"Error: workdir {cwd!r} is not a directory.",
                reason="invalid_arguments" if workdir else "config:workdir_missing",
            )
        seconds = self._resolve_timeout(timeout)
        _expire_outputs()

        try:
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", _with_path(command)],
                cwd=cwd,
                env=spawn_env(os.environ),  # only the harness's own commands, first (issue #969)
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,  # merge stderr into stdout, preserving interleaving
                bufsize=0,  # bytes as they come: the file holds what the command wrote
                start_new_session=True,  # own process group so a timeout kills children too
            )
        except OSError as exc:
            return tool_failed(f"Couldn't start a shell: {exc}", reason="exception")

        # Both must happen before the one deadline: the output ends, and the command exits. Neither
        # implies the other (a command can close its output and work on, or exit and leave something
        # in the background still holding it), and how much was written decides nothing.
        deadline = time.monotonic() + seconds
        output = _Output(proc.stdout, self._max_output)
        reader = threading.Thread(target=output.read, daemon=True)
        reader.start()
        reader.join(seconds)
        held = reader.is_alive()
        exited = _exits_by(
            proc, deadline
        )  # asked before any kill, so the code is the command's own
        timed_out = held or not exited
        if timed_out:
            _kill_group(proc)
            reader.join(self._drain_timeout)  # bounded: an escaped grandchild can't hang us
            self._reap(proc)
        escaped = reader.is_alive()
        output.finish()

        status = []
        if exited:
            status.append(f"[exit code: {proc.returncode}]")
        if timed_out:
            status.append(_timeout_line(seconds, exited=exited, escaped=escaped))
        # A nonzero exit is the command's answer, which the tool delivered: `outcome=ok`, never a
        # tool failure. So is a long output, which adds only `cut_at=` (issue #892).
        result = self._format(output, status)
        if output.cut:
            result = tool_cut(result, at=self._max_output)
        if timed_out:
            return tool_failed(
                result,
                reason="timeout",
                error=f"the command ran past its {seconds}s timeout and was killed",
            )
        return result

    def _resolve_timeout(self, timeout: int | None) -> int:
        """The effective timeout: the (clamped) default when unset/invalid, else clamped."""
        if timeout is None:
            return self._default_timeout
        try:
            seconds = int(timeout)
        except (TypeError, ValueError):
            return self._default_timeout
        return max(1, min(seconds, self._max_timeout))

    def _reap(self, proc: subprocess.Popen) -> None:
        """Wait for a just-killed process, bounding the wait so it can't hang the turn."""
        try:
            proc.wait(timeout=self._drain_timeout)
        except subprocess.TimeoutExpired:
            pass  # give up rather than block the turn: SIGKILL is pending on a stuck syscall

    def _format(self, output: _Output, status: list[str]) -> str:
        """Assemble the model-readable result: the output, then one status line per fact.

        A cut output's file is named twice: in the marker, and again at the foot. The transcript
        keeps only the start and the last few hundred characters of a long result
        (`_session._elide`), so the marker in the middle is gone by the next wake and the foot is
        what still says where the whole output is.
        """
        lines = [output.text().rstrip() or "(no output)"]
        if output.path is not None:
            lines.append(f"[saved output: {output.path}]")
        return "\n".join([*lines, *status])


def _timeout_line(seconds: int, *, exited: bool, escaped: bool) -> str:
    """What the timeout found: the command, or only something it left running on its output."""
    if not exited:
        return f"[timed out after {seconds}s and was killed]"
    left = "the command had exited, but a process it left running still held its output"
    if escaped:
        return f"[timed out after {seconds}s: {left}, and may still be running]"
    return f"[timed out after {seconds}s: {left}, and was killed]"


class _Output:
    """A command's output: the start and the end in memory, and all of it in a file once it is long.

    `read` runs on a daemon thread and reads until the command closes its output. What it holds is
    bounded whatever the command writes: at most `cap` characters of text (plus as much again of the
    end, between trims), and the raw bytes only until there are more than `cap` characters, when
    they move to the file (`_save`). **Nothing that goes wrong with the file touches the command**:
    the reading goes on, and the marker says the output could not be saved.

    `finish` ends it from the calling thread. After it the object no longer changes, even if the
    reader is still blocked on a pipe that a process outside the killed group holds open.
    """

    _CHUNK = 65_536

    def __init__(self, stream, cap: int) -> None:
        self._stream = stream
        self._cap = cap
        self._head_size = cap * HEAD_PERCENT // 100
        self._tail_size = cap - self._head_size
        # What `Popen(text=True, errors="replace")` would decode with: undecodable bytes are
        # replaced, never fatal, and a progress bar's bare ``\r`` reads as a line.
        decoder = codecs.getincrementaldecoder(locale.getpreferredencoding(False))("replace")
        self._decoder = io.IncrementalNewlineDecoder(decoder, translate=True)
        self._lock = threading.Lock()
        self._finished = False
        self._head = ""
        self._tail: list[str] = []
        self._tail_length = 0
        self._raw = bytearray()  # every byte so far, until the output is long enough for a file
        self._file: io.BufferedWriter | None = None
        self._saved = 0
        self._dropped = False  # the file is at `MAX_SAVED` and there was more
        self._unsaved: str | None = None  # why there is no file
        self._in_scratch = False
        self.total = 0
        self.path: Path | None = None

    @property
    def cut(self) -> bool:
        """Was there more than the result can show?"""
        return self.total > self._cap

    def read(self) -> None:
        try:
            while data := self._stream.read(self._CHUNK):
                with self._lock:
                    if self._finished:
                        return
                    self._take(data, self._decoder.decode(data))
        except (ValueError, OSError):
            pass  # the stream went away under us
        finally:
            self._stream.close()  # a process that outlived the kill gets SIGPIPE, not a full pipe

    def finish(self) -> None:
        with self._lock:
            self._finished = True
            self._take(b"", self._decoder.decode(b"", True))
            if self._file is not None:
                try:
                    self._file.close()
                except OSError as error:
                    self._abandon(error)

    def text(self) -> str:
        """The whole output, or its start and its end around the marker."""
        tail = "".join(self._tail)
        if not self.cut:
            return self._head + tail
        return f"{self._head}\n{self._marker()}\n{tail[-self._tail_size :]}"

    def _marker(self) -> str:
        left_out = f"{self.total - self._cap:,} of {self.total:,} characters left out here"
        if self.path is None:
            return f"[output cut: {left_out}. The full output could not be saved: {self._unsaved}]"
        where = f"saved in your scratch folder: {self.path}"
        if not self._in_scratch:
            where = f"saved, and deleted after {OUTPUT_KEPT_DAYS} days: {self.path}"
        if self._dropped:
            size = MAX_SAVED // (1024 * 1024)
            return (
                f"[output cut: {left_out}. Only the first {size} MiB of the output was kept, and "
                f"the rest was dropped. What was kept is {where}]"
            )
        return f"[output cut: {left_out}. The full output is {where}]"

    def _take(self, data: bytes, text: str) -> None:
        self.total += len(text)
        room = self._head_size - len(self._head)
        self._head += text[:room]
        if rest := text[room:]:
            self._tail.append(rest)
            self._tail_length += len(rest)
            if self._tail_length > 2 * self._tail_size:  # trimmed at twice its size, not each time
                self._tail = ["".join(self._tail)[-self._tail_size :]]
                self._tail_length = self._tail_size
        self._save(data)

    def _save(self, data: bytes) -> None:
        if self._file is None:
            if self.path is not None or self._unsaved is not None:
                return
            self._raw += data
            if not self.cut:
                return
            data, self._raw = bytes(self._raw), bytearray()
        try:
            if self._file is None:
                self._open()
            room = MAX_SAVED - self._saved
            self._dropped = self._dropped or len(data) > room
            self._saved += self._file.write(data[:room])
        except OSError as error:
            self._abandon(error)

    def _open(self) -> None:
        """Create the file: exclusively, mode 600, as the agent's own user (`mkstemp` is all three)."""
        folder = Path(_home(), "scratch")
        self._in_scratch = folder.is_dir()
        if not self._in_scratch:
            folder = _kept_folder()
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        handle, name = tempfile.mkstemp(dir=folder, prefix=f"shell-output-{now}-", suffix=".txt")
        self.path = Path(name)
        self._file = os.fdopen(handle, "wb")

    def _abandon(self, error: OSError) -> None:
        """Give the file up, and take what was written with it: a full disk needs the room back."""
        self._unsaved = error.strerror or str(error)
        file, self._file = self._file, None
        path, self.path = self.path, None
        for undo in (file and file.close, path and path.unlink):
            try:
                if undo:
                    undo()
            except OSError:
                pass


def _home() -> str:
    return os.path.expanduser("~")


def _kept_folder() -> Path:
    """Where a long output goes when there is no ``~/scratch``: under the agent's own harness home."""
    root = os.environ.get("HARNESS_HOME") or Path(_home(), DEFAULT_DIRNAME)
    return Path(root, OUTPUT_DIRNAME).absolute()


def _expire_outputs() -> None:
    """Remove this tool's expired files from the kept folder; no command ever fails for it."""
    try:
        for path in expired_outputs(_kept_folder().iterdir()):
            path.unlink(missing_ok=True)
    except OSError:
        pass  # nothing was ever saved there, or it is refused: the sweep is what reports that


def expired_outputs(paths: Iterable[Path], *, now: float | None = None) -> list[Path]:
    """Which of ``paths`` this tool saved more than `OUTPUT_KEPT_DAYS` ago, by name and age.

    Never asked about ``~/scratch``, which expires by its own rule.
    """
    oldest = (time.time() if now is None else now) - OUTPUT_KEPT_DAYS * 24 * 60 * 60
    expired = []
    for path in paths:
        if _SAVED_NAME.match(path.name):
            try:
                status = path.lstat()
            except OSError:
                continue  # gone already
            if stat.S_ISREG(status.st_mode) and status.st_mtime < oldest:
                expired.append(path)
    return expired


def _exits_by(proc: subprocess.Popen, deadline: float) -> bool:
    """Wait for the command to exit, until ``deadline`` (`time.monotonic`)."""
    try:
        proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return False
    return True


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the command's whole process group, falling back to the process itself.

    ``start_new_session=True`` makes the child a new session/group **leader**, so the
    group's id equals ``proc.pid``. Signalling ``proc.pid`` as a group therefore hits the
    command and every child it spawned in one shot — and can never hit the harness's own
    group (whose id is a different pid), even in the brief window before ``setsid`` runs
    (there, no group with that id exists yet → `ProcessLookupError` → the process-only
    fallback). A bare ``proc.kill()`` would orphan the command's children.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()
