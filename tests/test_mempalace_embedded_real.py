"""A palace is opened without ``orjson``, on the real MemPalace and ChromaDB (issue #1068).

``orjson`` has three open advisories with no fixed release. ChromaDB requires it, so the
``mempalace`` extra installs it, and `osv-scanner.toml` dismisses the three because ChromaDB calls
it only in its HTTP client and its HTTP server, and the harness opens a palace only embedded. This
file is what fails the day either half stops being true:

- **Embedded, as shipped:** both adapters file and recall, and the scrub, the prune and the palace
  check run, with every call of ``orjson`` recorded. There are none, and the only loaded module that
  holds ``orjson`` at all is the HTTP client's base class, which ChromaDB imports and does not use.
- **Set to HTTP**, by variable and by ``.env``: every one of those refuses, and nothing reaches the
  server the setting names.

That nothing in the package reaches MemPalace around the check is `test_mempalace_embedded.py`'s,
which reads every module. Each arm is a process of its own, because ChromaDB and MemPalace read the setting as they are
imported. Marked ``mempalace``: run it with ``uv run --extra mempalace pytest -m mempalace``.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading

import pytest

pytestmark = pytest.mark.mempalace

pytest.importorskip("mempalace")

HTTP = "chromadb.api.fastapi.FastAPI"

# What each arm runs. It wraps orjson before anything else is imported, so no module can hold an
# unwrapped function, and prints one JSON line last.
DRIVER = r"""
import contextlib, io, json, logging, os, sys
from pathlib import Path

import orjson

calls = []

def recorded(name, real):
    def call(*args, **kwargs):
        frame = sys._getframe(1)
        calls.append(f"{name} {frame.f_globals.get('__name__')}:{frame.f_lineno}")
        return real(*args, **kwargs)
    return call

# Every function, whatever a later release adds; the exception types are classes and stay.
wrapped = [
    name for name in dir(orjson)
    if not name.startswith("_") and callable(getattr(orjson, name))
    and not isinstance(getattr(orjson, name), type)
]
for name in wrapped:
    setattr(orjson, name, recorded(name, getattr(orjson, name)))
assert {"loads", "dumps"} <= set(wrapped)
ours = {id(orjson)} | {id(getattr(orjson, name)) for name in wrapped}

from basecradle_harness import _palace_check, _prune, _scrub
from basecradle_harness._memory_provider import MemoryExchange, MemoryScope
from basecradle_harness._mempalace import MemPalaceMemoryProvider
from basecradle_harness._mempalace_provider import MemPalaceProvider

errors = []

class Errors(logging.Handler):
    def emit(self, record):
        if record.levelno >= logging.ERROR:
            errors.append(record.getMessage())

logging.getLogger("basecradle_harness").addHandler(Errors())

TIMELINE = "019a3b2c-4d5e-7f60-8a1b-2c3d4e5f6a7b"
scope = lambda query=None: MemoryScope(
    agent="019a3b2c-4d5e-7f60-8a1b-000000000001", timeline=TIMELINE, query=query
)
outcomes = {}

def attempt(label, fn):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = fn()
        except Exception as error:
            result = type(error).__name__
    outcomes[label] = [result, "MemPalace memory is refused" in err.getvalue()]

for name, adapter in (("mempalace", MemPalaceProvider), ("mempalace-previous", MemPalaceMemoryProvider)):
    home = Path(sys.argv[1]) / name
    palace = home / "mempalace"
    palace.mkdir(parents=True)
    os.environ["HARNESS_MEMORY_PROVIDER"] = name
    provider = adapter(palace, agent="nova")
    said = (
        ("Where is the spare key?", "Under the blue flowerpot."),
        ("What is the cat called?", "Marmalade."),
    )
    for number, (user, reply) in enumerate(said, start=1):
        exchange = MemoryExchange(
            user=f"[2026-12-12T10:00:0{number}Z] john: {user}", assistant=reply, scope=scope(),
            item=f"019e7800-0000-7000-8000-{number:012x}",
        )
        attempt(f"{name} observe {number}", lambda: provider.observe(exchange))
    attempt(f"{name} context", lambda: "flowerpot" in (provider.context(scope("the spare key")) or ""))
    attempt(f"{name} tool", lambda: "Marmalade" in provider.tools()[0].run(query="the cat's name"))
    attempt(f"{name} scrub", lambda: _scrub.main(["--palace", str(palace), "--apply"]))
    attempt(f"{name} prune", lambda: _prune.main(["--palace", str(palace)]))
    attempt(f"{name} check", lambda: _palace_check.main([str(home)]))
    attempt(f"{name} practice", lambda: _palace_check.main([str(home), "--practice-observe"]))

during = list(calls)
holders = sorted(
    name for name, module in list(sys.modules.items())
    if module is not sys.modules["__main__"] and name.partition(".")[0] != "orjson"
    and any(id(value) in ours for value in list(vars(module).values()))
)
# The recorder is live: ChromaDB's own HTTP error path, called by hand, is recorded.
import httpx
from chromadb.api.base_http_client import BaseHTTPClient

with contextlib.suppress(Exception):
    BaseHTTPClient._raise_chroma_error(
        httpx.Response(500, text="{}", request=httpx.Request("GET", "http://127.0.0.1/"))
    )
print(json.dumps({
    "outcomes": outcomes, "calls": during, "holders": holders, "errors": errors,
    "control": len(calls) - len(during),
}))
"""

NAMES = ("mempalace", "mempalace-previous")
STEPS = ("observe 1", "observe 2", "context", "tool", "scrub", "prune", "check", "practice")


class _Server:
    """A loopback port that counts who connects and hangs up, so a client that did fails at once."""

    def __enter__(self):
        self.connections = 0
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self._thread = threading.Thread(target=self._count, daemon=True)
        self._thread.start()
        return self

    def _count(self):
        while True:
            client, _ = self._socket.accept()
            client.close()
            if self._closing:
                return
            self.connections += 1

    _closing = False

    def __exit__(self, *_):
        self._closing = True
        socket.create_connection(("127.0.0.1", self.port)).close()
        self._thread.join(timeout=10)
        self._socket.close()


def _run(tmp_path, *, env=None, dotenv=None) -> dict:
    """Run the driver in a working directory of its own, with the ChromaDB settings given."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    if dotenv is not None:
        (cwd / ".env").write_text("".join(f"{k}={v}\n" for k, v in dotenv.items()))
    clean = {k: v for k, v in os.environ.items() if not k.upper().startswith("CHROMA_")}
    done = subprocess.run(
        [sys.executable, "-c", DRIVER, str(tmp_path / "homes")],
        check=False,  # asserted below, with the child's stderr
        cwd=cwd,
        env={**clean, **(env or {})},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.splitlines()[-1])


def test_no_path_to_an_embedded_palace_calls_orjson(tmp_path):
    ran = _run(tmp_path)

    assert ran["calls"] == []
    assert ran["holders"] == ["chromadb.api.base_http_client"]
    # Every step did its work, and the recorder records: the zero above is a zero.
    worked = {"observe 1": None, "observe 2": None, "context": True, "tool": True}
    assert ran["outcomes"] == {
        f"{name} {step}": [worked.get(step, 0), False] for name in NAMES for step in STEPS
    }
    assert ran["control"] == 1
    assert ran["errors"] == []


@pytest.mark.parametrize("by", ["variable", "dotenv"])
def test_a_palace_is_refused_when_chromadb_is_set_to_its_http_client(tmp_path, by):
    with _Server() as server:
        setting = {
            "CHROMA_API_IMPL": HTTP,
            "CHROMA_SERVER_HOST": "127.0.0.1",
            "CHROMA_SERVER_HTTP_PORT": str(server.port),
        }

        ran = _run(tmp_path, **({"env": setting} if by == "variable" else {"dotenv": setting}))

        assert server.connections == 0

    commands = ("scrub", "prune", "check", "practice")
    assert ran["outcomes"] == {
        f"{name} {step}": [1, True] if step in commands else ["PalaceRefused", False]
        for name in NAMES
        for step in STEPS
    }
    assert ran["calls"] == []
    assert "chromadb.api.fastapi" not in ran["holders"]
    assert ran["control"] == 1
    assert [line for line in ran["errors"] if "Memory is off" in line and "chroma_api_impl" in line]


@pytest.mark.parametrize(
    ("setting", "value", "error"),
    [
        ("chroma_server_headers", '["Bearer fake-header-value"]', "ValidationError"),
        ("chroma_server_cors_allow_origins", "fake-header-value", "SettingsError"),
    ],
)
def test_a_setting_chromadb_cannot_read_is_named_and_its_value_is_not(
    tmp_path, setting, value, error
):
    """Pydantic's real error can quote the value; the whole chain a wake would log must not."""
    script = (
        "import traceback\n"
        "from basecradle_harness._mempalace import PalaceRefused, _import\n"
        "try:\n    _import('palace')\n"
        "except PalaceRefused:\n    print(traceback.format_exc())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        cwd=tmp_path,
        env={**os.environ, setting.upper(): value},
        capture_output=True,
        text=True,
        timeout=120,
    )

    said = done.stdout + done.stderr
    assert f"{error}: {setting}" in said
    assert "fake-header-value" not in said
