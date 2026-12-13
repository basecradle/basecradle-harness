"""The edge where an agent's words leave: a publish that carries a protected secret is refused.

`@origin`'s law of 2026-12-11 (`constitution.md` → Security and Responsibility; issue #1087): an
agent that knows a secret is not a leak, and a secret is stopped where something is **published**.
So at each place the harness sends what an agent composed to a timeline or a person, what is going
out is compared with the exact values on the closed list (`_secret.credential_in`). On a match the
tool call fails and nothing is sent, in whole or in part. Nothing is redacted, and no edited copy
goes out in the original's place: the agent reads why, and sends again without the value.

The seams, and what each compares:

- a message (`_reads.MessagesTool`): the body;
- a task (`_tasks.TasksTool`): the instructions and the activation time as the agent wrote them,
  because every viewer of the timeline reads a task;
- a file (`_assets._upload`, which every generated image and video and the code-execution harvest
  also go through): the bytes, the filename and the description;
- a direct message (`_direct_message`): the body;
- a call to an MCP tool its server file lists under ``publish_tools`` (`_mcp.McpTool`): every string
  in the arguments.

**Using a secret is not publishing it**, so nothing else is compared: not a model call, a fetch, a
browser form, code execution, the shell, or an MCP tool nobody listed. A webhook endpoint's
description and a timeline's name are not compared either, by the same ruling.

**A new place that sends an agent's words or files to a timeline, a person or a mail server calls
`refuse_secrets` first**, before any network call, or the edge has a hole nobody can see.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping

from basecradle_harness._observability import kv
from basecradle_harness._secret import PublishRefused, credential_in

_log = logging.getLogger("basecradle_harness")


def refuse_secrets(*payloads: object, tool: str, what: str) -> None:
    """Raise `PublishRefused` when any of `payloads` carries a credential's exact value.

    `what` is how the refusal names the thing to the agent (``this message``), and `tool` is the
    seam on the one `publish refused` line it leaves. A payload is text, bytes, ``None``, or any
    nesting of lists and mappings, in which every string is compared, a mapping's keys included: a
    model's arguments are whatever JSON it wrote, whatever the schema asked for.
    """
    for payload in _texts(payloads):
        credential = credential_in(payload)
        if credential is not None:
            _log.warning("publish refused %s", kv(tool=tool, credential=credential))
            raise PublishRefused(what, credential)


def refuse_media_secrets(filename: str | None, description: str | None, prompt: str) -> None:
    """Refuse a generated file by the words it would be published under, before it is generated.

    A media tool uploads through `_assets._upload`, which compares what it is handed, but that is
    after the vendor was paid and after `_media.slugify` rewrote the name. So each compares first
    what the agent wrote: its filename and description, and its `prompt` where the tool names or
    describes the file by it. A prompt that reaches neither is use, like any model call.
    """
    refuse_secrets(filename or prompt, description or prompt, tool="upload", what="this file")


def _texts(value: object) -> Iterator[str | bytes]:
    """Every string and bytes value in `value`, at any depth."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str | bytes):
            yield item
        elif isinstance(item, Mapping):
            pending += [*item.keys(), *item.values()]
        elif isinstance(item, list | tuple):
            pending += item
