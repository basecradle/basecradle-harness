"""A credential held by a harness object, kept out of every representation of that object.

Issue #599 (class: basecradle#612): *a generic serializer or representation of an object holding a
credential emits the credential.* A key held as a plain attribute sits in the object's ``__dict__``,
and that one fact is what makes ``vars()``, a crash reporter's frame expansion (Sentry, ``rich``,
``cgitb`` render locals one level deep through ``__dict__``), ``json.dumps(vars(o), default=str)``
and ``json.dump(o, fp, default=vars)`` emit it — the last one *even when it then raises* on a
circular reference, because the bytes are already on the stream. It is also what lets
``__reduce__`` hand the key to ``pickle``. ``repr`` never needed the attribute to be public to leak:
a dataclass's generated ``__repr__`` prints every field.

`Secret` closes all of those at the value rather than at each holder. It has no ``__dict__`` (a
slot), so a walk that reaches it finds nothing to expand; its ``repr`` and ``str`` are a fixed
``[REDACTED]``; and it refuses ``__reduce__`` with a `TypeError` naming the risk, which is the error
``pickle`` already raises for an object it cannot serialize. A **copy** is allowed and returns the
same object: the value is immutable, a copy duplicates no bytes, and refusing it would break
``dataclasses.asdict`` and ``copy.deepcopy`` of a holder for no gain — the leak was never the copy,
it was the plain attribute the copy carried. `reveal` is the one way out, called on the line that
hands the key to a vendor.

What it does not do, stated: a credential a **vendor SDK** keeps on its own client object (the
``openai`` client's ``api_key``, say) is that vendor's attribute, reached only through our private
``_client``; reimplementing vendor clients is not this module's job. An adapter that wants that
object out of every representation of itself holds it in a `Sealed` — the Google adapter's
service-account credential and the Anthropic adapter's SDK client do.

**Every credential held here is known by value**: a `Secret` built as a credential (the default)
is listed by `known_secrets` for as long as something holds it. The list holds the `Secret` objects
themselves, weakly, never their values, so it adds no plain copy of a credential and keeps none
alive. A value wrapped only to keep it out of a representation, not because it is a credential (an
MCP server's ``env`` entry whose name names none and which its file does not list under
``secret_keys``), says so with ``credential=False`` and is not listed.

**One place replaces a value from that list, and nowhere else does** (`without_held_values`, issue
#1077): `_brain_check._text`, the brain check's verdict, which is read by the program that ran the
check. A vendor can echo back the key it was sent, so the values this process itself holds are taken
out of that text. It knows no key's shape and reads no name in the text: a value the process holds,
or nothing. Everything else is kept as it was written, a vendor's error included (issue #1092).

**The same list is what a publish is compared with** (`credential_in`, issue #1087): a message, a
file, a direct message, a task or a listed MCP call that carries one of these values is refused
whole (`PublishRefused`, raised by `_publish.refuse_secrets`). It replaces nothing: the agent reads
the refusal, which names the credential and never its value, and sends again without it. A notice the
harness posts itself is compared the same way, and one whose vendor text carries a value is posted
without that text (`_report._postable`, issue #1092).
"""

from __future__ import annotations

import hmac
import os
import re
import threading
import weakref
from typing import Any

_REDACTED = "[REDACTED]"

#: The words a credential's name ends in. An environment variable or an MCP server's ``env`` key is
#: judged by its name alone (`names_a_credential`); no text is ever read for one of these. A
#: credential under any other name in an MCP server's file is listed there (``secret_keys``).
CREDENTIAL_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSPHRASE", "PASS")
_CREDENTIAL_NAME = re.compile(f"[A-Z0-9_]*(?:{'|'.join(CREDENTIAL_WORDS)})(?:_BASE)?")

#: The shortest held value `without_held_values` takes out of a text: a shorter one can be an
#: ordinary word.
HELD_VALUE_FLOOR = 20

#: The shortest held value a publish is compared with (`credential_in`). Lower than
#: `HELD_VALUE_FLOOR` because the two do different things on a chance match: that one rewrites a
#: vendor's words; this one hands the agent an error it can act on, or leaves a vendor's words out
#: of a notice that says so.
PUBLISH_VALUE_FLOOR = 8

#: What `credential_in` calls a credential whose holder gave it no name.
UNNAMED = "an unnamed credential"


class Secret:
    """A credential string that never appears in a representation of whatever holds it.

    >>> key = Secret("sk-example")
    >>> key
    Secret('[REDACTED]')
    >>> key.reveal()
    'sk-example'

    `name` is what the credential is called where it was configured (``AI_API_KEY``), which is how a
    refused publish names it (`credential_in`). It is not secret.
    """

    __slots__ = ("__weakref__", "_value", "name")

    def __init__(self, value: str, *, credential: bool = True, name: str | None = None) -> None:
        self._value = value
        self.name = name
        if credential and value:
            with _HELD_LOCK:
                _HELD[id(self)] = self

    def reveal(self) -> str:
        """The credential itself — for the call that sends it, and nothing else."""
        return self._value

    def __repr__(self) -> str:
        return f"Secret({_REDACTED!r})"

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        # Equality is what lets two configs holding the same key compare equal; compared in
        # constant time because it is a credential. No `__hash__`: nothing needs one, and a hash of
        # the value is one more thing derived from it.
        if not isinstance(other, Secret):
            return NotImplemented
        return hmac.compare_digest(self._value.encode(), other._value.encode())

    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self) -> Any:
        raise TypeError(
            "A Secret cannot be serialized: it holds a credential, and pickling it would write "
            "the credential into the bytes. Rebuild the object holding it from its environment "
            "instead of serializing it."
        )

    def __copy__(self) -> Secret:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Secret:
        return self


class Sealed:
    """An object holding a credential — a vendor SDK client, a credentials object — kept out of
    every representation of whatever holds *it*.

    `Secret` holds a string; this holds an object that keeps its own credential in its own
    ``__dict__`` (a Google credentials object's signer and bearer token, an SDK client's
    ``api_key``), and keeps the same promise for it: no ``__dict__`` to walk, a redacted ``repr``,
    and no pickling. A copy returns the same object, for `Secret`'s reason.
    """

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value

    def __repr__(self) -> str:
        return f"Sealed({_REDACTED!r})"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("A sealed credential cannot be serialized.")

    def __copy__(self) -> Sealed:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Sealed:
        return self


#: Every credential `Secret` alive in this process, by `id`, held weakly: an entry goes when its
#: `Secret` does. Keyed by `id` because a `Secret` is unhashable on purpose (its hash would be one
#: more thing derived from the value).
_HELD: weakref.WeakValueDictionary[int, Secret] = weakref.WeakValueDictionary()

#: Held while `_HELD` is written or read, so a `Secret` built on one thread never changes the
#: mapping under a snapshot another thread is taking (`known_secrets`).
_HELD_LOCK = threading.Lock()


def _alive() -> list[Secret]:
    """Every credential `Secret` alive in this process."""
    with _HELD_LOCK:
        return list(_HELD.values())


def known_secrets() -> list[str]:
    """The value of every credential `Secret` alive in this process."""
    return [held.reveal() for held in _alive()]


def names_a_credential(name: str) -> bool:
    """Whether `name` (an environment variable's, an MCP server's ``env`` key or header) names a
    credential: upper-cased with ``-`` read as ``_``, it is capitals, digits and ``_`` ending in one
    of `CREDENTIAL_WORDS` and, optionally, ``_BASE`` (``AI_API_KEY``, ``X-API-Key``)."""
    return _CREDENTIAL_NAME.fullmatch(name.upper().replace("-", "_")) is not None


def _held_credentials() -> list[tuple[str, str]]:
    """The closed list, as ``(name, value)``, longest value first: every environment variable whose
    name names a credential, and every credential `Secret` alive.

    A value held under several names keeps one: an environment variable's before a `Secret`'s, and a
    named `Secret`'s before an unnamed one's. Values are stripped, as a vendor echoes a key: an
    ``agent.env`` value can carry a trailing newline.

    Read on every call, never cached: the environment can change under a running process, and a
    cache would be one more place a credential sits in plain text."""
    names: dict[str, str] = {}
    for name, value in os.environ.items():
        if names_a_credential(name):
            names.setdefault(value.strip(), name)
    for held in sorted(_alive(), key=lambda held: held.name is None):
        names.setdefault(held.reveal().strip(), held.name or UNNAMED)
    return sorted(((n, v) for v, n in names.items()), key=lambda pair: len(pair[1]), reverse=True)


def configured_values() -> list[str]:
    """The credentials this process holds, by value, longest first, each at least
    `HELD_VALUE_FLOOR` long: what `without_held_values` replaces."""
    return [value for _, value in _held_credentials() if len(value) >= HELD_VALUE_FLOOR]


def credential_in(payload: str | bytes) -> str | None:
    """The **name** of the first credential this process holds whose exact value is in `payload`,
    or ``None`` (issue #1087). Never the value.

    The same closed list `configured_values` reads, from `PUBLISH_VALUE_FLOOR` up. Text is compared
    as text, and bytes with the value's UTF-8 bytes. Exact comparison and nothing else: no pattern
    is made from a value, and the payload is not decoded, unpacked or joined to another, so a value
    that is base64-encoded, inside an archive or split across two payloads is not found."""
    for name, value in _held_credentials():
        if len(value) < PUBLISH_VALUE_FLOOR:
            return None  # longest first, so every value after this one is shorter still
        # `surrogateescape` is how `os.environ` holds a byte that is not UTF-8: this gives it back.
        wanted = value.encode("utf-8", "surrogateescape") if isinstance(payload, bytes) else value
        if wanted in payload:
            return name
    return None


class PublishRefused(Exception):
    """A publish that carried the exact value of a credential this process holds (issue #1087).

    Raised before anything is sent, by `_publish.refuse_secrets`. Its text is what the agent reads
    as the tool's result. It carries the credential's `credential` name and never the value.
    """

    def __init__(self, what: str, credential: str) -> None:
        super().__init__(
            f"Refused: {what} carries the value of {credential}, a secret provisioned for you. "
            "Nothing was sent. Remove the value and send it again. Using the key is allowed; "
            "publishing it is not."
        )
        self.credential = credential
        self.what = what

    def reissued(self) -> str:
        """The refusal of a call the recovery is making again, whose first outcome is unknown.

        The wake that first made it died before recording it, and it may have gone out then: the
        credential can have been provisioned in between. "Nothing was sent" could be false here, and
        would invite a second post (as `_elision.refusal` and `_arguments.refusal` say it)."""
        return (
            f"Refused: {self.what} carries the value of {self.credential}, a secret provisioned for "
            "you. It was not sent again. The wake that first made this call was killed before its "
            "result was recorded, so whether it reached anyone is unknown: check for yourself before "
            "sending anything. Using the key is allowed; publishing it is not."
        )


def without_held_values(text: str) -> str:
    """`text` with every credential this process holds (`configured_values`) as ``[redacted]``.

    For the brain check's report alone (`_brain_check._text`), and no other caller is added: a
    vendor's error is kept as written, or left out of a notice whole. Each value is found exactly
    (`str.find`): no pattern is made from one, and nothing else in the text is read or changed."""
    for value in configured_values():
        at = text.find(value)
        while at != -1:
            text = f"{text[:at]}[redacted]{text[at + len(value) :]}"
            at = text.find(value, at + len("[redacted]"))
    return text


def secret(value: str | None, name: str | None = None) -> Secret | None:
    """`value` held as a `Secret` under `name`, or ``None`` when there is no credential (``None`` or empty).

    The harness's credential arguments are optional — ``None`` means *read the environment at call
    time* — so a holder wraps through this rather than branching at every constructor.
    """
    return Secret(value, name=name) if value else None


def reveal(value: Secret | None) -> str | None:
    """The credential inside `value`, or ``None`` — the counterpart to `secret`."""
    return value.reveal() if value is not None else None
