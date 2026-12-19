"""A hosted MCP server's OAuth sign-in: one approval, then every wake is signed in (issue #1123).

A hosted MCP server that has no API key signs its callers in with OAuth, the way the
[MCP authorization specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
says. A person approves **once**, in a browser (`_mcp_sign_in`, the ``sign-in`` command); what that
leaves is a **refresh token**, which a wake trades for a short-lived access token. This module is the
wake's half, and it holds nothing about any one vendor.

The config (``mcp/<name>.json``)
--------------------------------
``{"url": "https://host/mcp", "oauth": {…}}``. The block's keys are the names the ``sign-in`` command
prints, lower-cased: ``issuer``, ``resource``, ``client_id`` and ``refresh_token``, and for a client
that was issued a secret ``client_secret`` and ``token_endpoint_auth_method``. ``refresh_token`` and
``client_secret`` are credentials and held as `Secret`s, so a publish that carries one is refused.
``"oauth": {}`` is a server nobody has signed in to yet.

**The credentials go only where they were issued.** The refresh token is sent to the recorded
``issuer``'s own token endpoint, whatever the MCP server advertises today, and the access token only
to a ``url`` the recorded ``resource`` covers. A server that changes its authorization server, or an
operator who edits ``url`` to another host, gets a refusal to sign in again and never a credential.

The rotated token (``mcp-oauth/<file stem>.json`` in the config home)
---------------------------------------------------------------------
An authorization server **must** rotate a public client's refresh token: each use spends it and
returns the next. So the token in the config file is dead after the first renewal, and an agent that
kept only that one would work for one wake and be locked out on the next. The live pair is therefore
kept in a file of the harness's own, never written back into the operator's config, because a
provisioner that converges its config file would put the dead token back.

- **The state names the sign-in it descends from** (`McpOAuth.fingerprint`). While the config carries
  that sign-in, the state's newer token is used; a new sign-in in the config replaces it.
- **One process spends a refresh token at a time**: the directory is locked (`_locked`) across the
  read, the request and the write, because spending it twice is what a server reads as theft, and it
  then revokes the whole sign-in. No lock, no renewal.
- **The place to keep the new token is opened before the old one is spent**, so a home that cannot be
  written to is found while the sign-in is still good.
- **A stop cannot land between the two** (`_stop.holding`). A ``SIGKILL`` or a power loss there can:
  the new token was then issued to nobody, and the sign-in has to be made again. Nothing a client
  does closes that; the window is one request and one file write.
- **A live access token is reused across wakes**, so a sign-in is renewed once per access token's
  lifetime and not once per wake.

A sign-in that has stopped working never kills a wake: `SignInError` says why, beginning with one of
three words (``signed out``, ``refused``, ``unreachable``), and the server is absent for that wake.

How this differs from the two public runtimes read first (Hermes Agent and OpenClaw)
------------------------------------------------------------------------------------
Both keep their tokens in a store of their own that the sign-in itself writes, on the machine the
agent runs on. Here the sign-in is made on another machine and its result is *provisioned*, like any
key in an MCP server file, so there are two records and the fingerprint decides between them. From
Hermes comes the lock held across the request, and the binding of a token to the server it was
granted for. OpenClaw also marks a refresh whose outcome is unknown and then refuses to use that token
again; here the next wake tries it once more, because most such failures are a request that never
arrived, and a spent token is only refused, as it would be anyway.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Generator, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from basecradle_harness._deadline import bound_attempts
from basecradle_harness._secret import Secret
from basecradle_harness._stop import holding
from basecradle_harness._version import __version__

try:
    import fcntl
except ImportError:  # pragma: no cover - a platform with no advisory locks
    fcntl = None  # type: ignore[assignment]

_log = logging.getLogger("basecradle_harness")

#: The config home's directory for the pairs the harness keeps. Beside ``mcp/``, never in it: that
#: one is the operator's, and everything in it is a server.
STATE_DIR = "mcp-oauth"

#: What a pair is staged as before it replaces the last one: one fixed name per server, written only
#: under the directory's lock, so a killed writer's leftover is overwritten by the next renewal.
STAGED_SUFFIX = ".new"

#: The command that makes and revokes a sign-in, as a reason names it.
COMMAND = "basecradle-harness-mcp-oauth"

#: How long a renewal waits for another process's, which is a request or two.
_LOCK_WAIT = 60.0

#: How long before its end an access token is renewed ahead of use: this much, or a tenth of its
#: life when that is shorter, so a very short-lived token is not renewed on every request.
_EARLY = 30.0

#: The ways this client can prove who it is to a token endpoint.
AUTH_METHODS = ("none", "client_secret_basic", "client_secret_post")

_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})

#: RFC 6749's own alphabet for a token or a secret: printable ASCII. It is also what lets one be
#: written as a ``NAME=value`` line.
_VSCHAR = re.compile(r"[\x20-\x7e]+")

_REQUIRED = ("issuer", "resource", "client_id", "refresh_token")
_KEYS = (*_REQUIRED, "client_secret", "token_endpoint_auth_method")


class SignInError(Exception):
    """Why a server's sign-in cannot be used, in words someone can act on."""


class SignInRefused(SignInError):
    """The authorization server itself said no: asking again with the same tokens cannot help."""


# --- the config ---------------------------------------------------------------


@dataclass(frozen=True)
class McpOAuth:
    """One server's ``oauth`` block: the sign-in as it was provisioned, and where its state lives.

    `refresh_token` is ``None`` when nobody has signed in. `state` is the file the live pair is kept
    in. `server` and `url` are the server's own, for what a reason says.
    """

    server: str
    url: str
    state: Path
    issuer: str = ""
    resource: str = ""
    client_id: str = ""
    refresh_token: Secret | None = None
    client_secret: Secret | None = None
    token_endpoint_auth_method: str = "none"

    @property
    def fingerprint(self) -> str:
        """Which sign-in this is: a one-way hash, so the state can name it without repeating it."""
        token = self.refresh_token.reveal() if self.refresh_token else ""
        parts = [self.issuer, self.resource, self.client_id, token]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    @property
    def client(self) -> ClientIdentity:
        return ClientIdentity(self.client_id, self.client_secret, self.token_endpoint_auth_method)

    @property
    def remedy(self) -> str:
        return f"A new sign-in is made with `{COMMAND} sign-in {self.server} {self.url}`."


def parse_oauth(value: object, *, server: str, url: str, state: Path) -> McpOAuth:
    """An ``oauth`` block, validated. Anything wrong with it rejects the file, naming what.

    An empty string is an absent key, which is how a template renders a secret nobody has provisioned.
    """
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise ValueError("'oauth' must be an object of strings")
    unknown = sorted(set(value) - set(_KEYS))
    if unknown:
        raise ValueError(f"'oauth' has unknown keys {unknown}; it takes {list(_KEYS)}")
    if not is_secure(url):
        raise ValueError("a server that signs in with OAuth must be reached over https")
    given = {key: text.strip() for key, text in value.items() if text.strip()}
    if "refresh_token" in given:
        missing = [key for key in _REQUIRED if key not in given]
        if missing:
            raise ValueError(f"'oauth' has a refresh_token but no {', '.join(missing)}")
        if not covers(given["resource"], url):
            raise ValueError(
                f"'oauth' was signed in to {given['resource']}, which does not cover {url}"
            )
    secret = given.get("client_secret")
    method = given.get("token_endpoint_auth_method") or (
        "client_secret_basic" if secret else "none"
    )
    if method not in AUTH_METHODS or (method != "none" and not secret):
        raise ValueError(
            f"'oauth' token_endpoint_auth_method {method!r} is not usable here: it is one of "
            f"{list(AUTH_METHODS)}, and all but 'none' need a client_secret"
        )
    return McpOAuth(
        server=server,
        url=url,
        state=state,
        issuer=given.get("issuer", ""),
        resource=given.get("resource", ""),
        client_id=given.get("client_id", ""),
        refresh_token=_held(server, "refresh_token", given.get("refresh_token")),
        client_secret=_held(server, "client_secret", secret),
        token_endpoint_auth_method=method,
    )


def env_name(server: str, key: str) -> str:
    """What a sign-in's `key` is called outside the config file: ``SUNO_OAUTH_REFRESH_TOKEN``."""
    return f"{re.sub('[^A-Za-z0-9]', '_', server)}_OAUTH_{key}".upper()


def _held(server: str, key: str, value: str | None) -> Secret | None:
    return Secret(value, name=env_name(server, key)) if value else None


# --- talking to an authorization server ----------------------------------------


def is_secure(url: str) -> bool:
    """Whether `url` is https, or a loopback address, where there is no wire to listen on."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    return parsed.scheme == "https" or (parsed.scheme == "http" and parsed.host in _LOOPBACK)


def covers(resource: str, url: str) -> bool:
    """Whether the resource a token was issued for is `url`, or a path above it on the same origin."""
    try:
        outer, inner = httpx.URL(resource), httpx.URL(url)
    except httpx.InvalidURL:
        return False
    if (outer.scheme, outer.host, outer.port) != (inner.scheme, inner.host, inner.port):
        return False
    return f"{inner.path.rstrip('/')}/".startswith(f"{outer.path.rstrip('/')}/")


def _refuse_insecure(request: httpx.Request) -> None:
    """Every request, and every redirect one is sent on to: never over a wire anyone can read."""
    if not is_secure(str(request.url)):
        raise SignInError(f"refused: {request.url} is not https, so nothing is sent to it")


def oauth_http(timeout: float) -> httpx.Client:
    """The client every request of a sign-in goes through: https only, each held to a deadline.

    It follows no redirect by itself, so a request carrying a credential goes where it was sent.
    """
    client = httpx.Client(
        timeout=timeout,
        headers={"Accept": "application/json", "User-Agent": f"basecradle-harness/{__version__}"},
        event_hooks={"request": [_refuse_insecure], "response": []},
    )
    bound_attempts(client)
    return client


def send(http: httpx.Client, method: str, url: str, **kwargs: object) -> httpx.Response:
    """One request, its transport failure said in this module's words."""
    try:
        return http.request(method, url, **kwargs)  # type: ignore[arg-type]
    except httpx.TimeoutException as error:
        raise SignInError(f"unreachable: {url} did not answer in time") from error
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        raise SignInError(f"unreachable: {url}: {error}") from error


def fetch_document(http: httpx.Client, url: str) -> dict | None:
    """The JSON object at `url`, or ``None`` where there is none. Redirects are followed."""
    response = send(http, "GET", url, follow_redirects=True)
    if response.status_code >= 500 or response.status_code == 429:
        raise SignInError(f"unreachable: {url} answered HTTP {response.status_code}")
    return _json_object(response) if response.is_success else None


def _json_object(response: httpx.Response) -> dict | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def well_known(url: str, suffix: str) -> str:
    """`url` with ``/.well-known/<suffix>`` between its host and its path (RFC 8414, RFC 9728)."""
    parsed = httpx.URL(url)
    path = parsed.path.rstrip("/")
    return str(parsed.copy_with(path=f"/.well-known/{suffix}{path}", query=None, fragment=None))


def authorization_server(http: httpx.Client, issuer: str) -> dict:
    """`issuer`'s metadata, from the places the specification lists, in its order.

    A document whose ``issuer`` is not this one, character for character, is never used: that check
    is what stops one server's metadata standing in for another's.
    """
    candidates = [
        well_known(issuer, "oauth-authorization-server"),
        well_known(issuer, "openid-configuration"),
        f"{issuer.rstrip('/')}/.well-known/openid-configuration",
    ]
    claimed = None
    for url in dict.fromkeys(candidates):
        document = fetch_document(http, url)
        if document is None:
            continue
        if document.get("issuer") == issuer:
            return document
        claimed = document.get("issuer")
    if claimed is not None:
        raise SignInError(
            f"refused: the metadata for the authorization server {issuer} names another one, "
            f"{claimed!r}"
        )
    raise SignInError(f"refused: the authorization server {issuer} publishes no metadata")


def endpoint(metadata: Mapping[str, object], key: str) -> str:
    """One endpoint out of an authorization server's metadata, or a `SignInError` saying it has none."""
    url = metadata.get(key)
    if not isinstance(url, str) or not url:
        raise SignInError(
            f"refused: the authorization server {metadata.get('issuer')} has no {key}"
        )
    return url


@dataclass(frozen=True)
class ClientIdentity:
    """Who this client is to an authorization server, and how it proves it."""

    client_id: str
    secret: Secret | None = None
    method: str = "none"

    def authenticated(self, form: Mapping[str, str]) -> dict[str, object]:
        """The request arguments for `form`, carrying this client's identity (RFC 6749 §2.3.1)."""
        secret = self.secret.reveal() if self.secret else ""
        if self.method == "client_secret_basic":
            pair = f"{quote(self.client_id, safe='')}:{quote(secret, safe='')}"
            token = base64.b64encode(pair.encode()).decode()
            return {"data": dict(form), "headers": {"Authorization": f"Basic {token}"}}
        identity = {"client_id": self.client_id}
        if self.method == "client_secret_post":
            identity["client_secret"] = secret
        return {"data": {**form, **identity}}


def refusal(response: httpx.Response) -> str:
    """An authorization server's error, as it wrote it: its code and description, or the status."""
    body = _json_object(response) or {}
    words = [str(body[key]) for key in ("error", "error_description") if body.get(key)]
    return ": ".join(words) or f"HTTP {response.status_code}"


def request_tokens(
    http: httpx.Client, url: str, client: ClientIdentity, form: Mapping[str, str]
) -> dict:
    """A token endpoint's answer to `form`, checked to be a bearer token this client can send."""
    response = send(http, "POST", url, **client.authenticated(form))
    if response.status_code >= 500 or response.status_code in (408, 429):
        raise SignInError(f"unreachable: {url} answered HTTP {response.status_code}")
    body = _json_object(response)
    if not response.is_success or (body is not None and "error" in body):
        raise SignInRefused(f"refused: the authorization server said {refusal(response)}")
    if body is None or not is_token(body.get("access_token")):
        raise SignInError(f"refused: {url} answered without an access token")
    if str(body.get("token_type", "bearer")).lower() != "bearer":
        raise SignInError(f"refused: {url} issued a {body['token_type']!r} token, not a bearer one")
    return body


def is_token(value: object) -> bool:
    return isinstance(value, str) and _VSCHAR.fullmatch(value) is not None


def revoke_token(
    http: httpx.Client, url: str, client: ClientIdentity, token: str, hint: str
) -> None:
    """Revoke `token` at the revocation endpoint `url` (RFC 7009), or raise `SignInError`."""
    form = {"token": token, "token_type_hint": hint}
    response = send(http, "POST", url, **client.authenticated(form))
    if not response.is_success:
        raise SignInError(f"refused: the authorization server said {refusal(response)}")


def bearer_challenge(response: httpx.Response) -> dict[str, str]:
    """The parameters of a response's ``WWW-Authenticate: Bearer`` challenge, or an empty dict."""
    header = ", ".join(response.headers.get_list("www-authenticate"))
    _, found, params = re.sub(r"(?i)\bbearer\b", "Bearer", header).partition("Bearer")
    challenge: dict[str, str] = {}
    if found:
        for key, quoted, bare in re.findall(
            r'([A-Za-z_]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,"]+))', params
        ):
            challenge.setdefault(key.lower(), re.sub(r"\\(.)", r"\1", quoted) or bare)
    return challenge


# --- the live pair --------------------------------------------------------------


@dataclass(frozen=True)
class _Pair:
    """The tokens a sign-in holds now. `renew_at` is ``None`` when the server stated no lifetime."""

    refresh: Secret
    access: Secret | None = None
    renew_at: float | None = None


@contextlib.contextmanager
def _locked(folder: Path) -> Iterator[None]:
    """Hold `folder` against every other process that would spend one of its refresh tokens.

    Fails closed: spending one that another process may be spending is how a sign-in is lost, and not
    renewing costs one wake the server.
    """
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(folder, os.O_RDONLY)
    except OSError as error:
        raise SignInError(f"unreachable: the sign-in's state at {folder}: {error}") from error
    try:
        deadline = time.monotonic() + _LOCK_WAIT
        while True:
            try:
                if fcntl is None:  # pragma: no cover - a platform with no advisory locks
                    raise SignInError("unreachable: this platform has no file locks")
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SignInError(
                        f"unreachable: another process has held {folder} for {_LOCK_WAIT:.0f}s"
                    ) from None
                time.sleep(0.05)
            except OSError as error:
                raise SignInError(f"unreachable: {folder} cannot be locked: {error}") from error
        yield
    finally:
        os.close(descriptor)  # releases the lock


class SignIn:
    """One server's sign-in, as this process holds it: a live access token on demand."""

    def __init__(self, config: McpOAuth, timeout: float) -> None:
        self.config = config
        self._timeout = timeout
        self._pair: _Pair | None = None
        #: The pair in memory is newer than the file, which could not be written.
        self._unkept = False

    def access_token(self, refused: str | None = None) -> str:
        """An access token to send, renewed first when the last one has ended or was `refused`."""
        live = self._live(refused)
        if live is not None:
            return live
        config = self.config
        if config.refresh_token is None:
            raise SignInError(f"signed out: nobody has signed in to it yet. {config.remedy}")
        with _locked(config.state.parent):
            self._read()  # under the lock, so a renewal another process just made is the one used
            return self._live(refused) or self._renew()

    def _live(self, refused: str | None) -> str | None:
        pair = self._pair
        if pair is None or pair.access is None or pair.access.reveal() == refused:
            return None
        if pair.renew_at is not None and time.time() >= pair.renew_at:
            return None
        return pair.access.reveal()

    def _read(self) -> None:
        """Take up the pair on disk, or the provisioned sign-in when there is none on it yet."""
        config = self.config
        state = read_state(config)
        if self._unkept or (self._pair is not None and not state):
            return  # what this process holds is newer than what the disk says
        assert config.refresh_token is not None
        if state.get("revoked"):
            raise SignInError(f"signed out: its sign-in was revoked. {config.remedy}")
        self._pair = _Pair(
            refresh=_held(config.server, "refresh_token", state.get("refresh_token"))
            or config.refresh_token,
            access=_held(config.server, "access_token", state.get("access_token")),
            renew_at=state.get("renew_at"),
        )

    def _renew(self) -> str:
        """Spend the refresh token and keep what it returns. Called with the directory locked."""
        config = self.config
        assert self._pair is not None
        spent = self._pair.refresh.reveal()
        with oauth_http(self._timeout) as http:
            url = endpoint(authorization_server(http, config.issuer), "token_endpoint")
            with _staged(config.state) as keep, holding():
                asked = time.time()
                try:
                    body = request_tokens(
                        http,
                        url,
                        config.client,
                        {
                            "grant_type": "refresh_token",
                            "refresh_token": spent,
                            "resource": config.resource,
                        },
                    )
                except SignInRefused as error:
                    raise SignInError(
                        f"{error}. The sign-in has ended, or was revoked at the service. "
                        f"{config.remedy}"
                    ) from error
                # A server that does not rotate leaves the token out: the one sent is still good.
                rotated = body.get("refresh_token")
                refresh = rotated if is_token(rotated) else spent
                renew_at = _renew_at(asked, body.get("expires_in"))
                self._pair = _Pair(
                    refresh=_held(config.server, "refresh_token", refresh) or self._pair.refresh,
                    access=_held(config.server, "access_token", body["access_token"]),
                    renew_at=renew_at,
                )
                state = {
                    "sign_in": config.fingerprint,
                    "refresh_token": refresh,
                    "access_token": body["access_token"],
                    "renew_at": renew_at,
                }
                try:
                    keep(state)
                    self._unkept = False
                except OSError as error:
                    self._unkept = True
                    _log.error(
                        "MCP server %r: its renewed sign-in could not be kept in %s (%s). It works "
                        "until this process ends, and then it has to be made again.",
                        config.server,
                        str(config.state),
                        error,
                    )
        _log.info("MCP server %r: its sign-in was renewed.", config.server)
        return body["access_token"]


def _renew_at(asked: float, lifetime: object) -> float | None:
    """When to renew a token that lives `lifetime` seconds from `asked`; ``None`` when none is stated."""
    try:
        seconds = float(lifetime)  # type: ignore[arg-type]  # some servers send it as a string
    except (TypeError, ValueError):
        return None
    return asked + seconds - min(_EARLY, seconds / 10) if 0 < seconds < float("inf") else None


def read_state(config: McpOAuth) -> dict:
    """The state kept for **this** sign-in, or ``{}``: none yet, another sign-in's, or unreadable."""
    try:
        state = json.loads(config.state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        _log.warning(
            "MCP server %r: the sign-in kept in %s could not be read (%s); the provisioned one is "
            "used, which works only if it was never renewed.",
            config.server,
            str(config.state),
            error,
        )
        return {}
    if not isinstance(state, dict) or state.get("sign_in") != config.fingerprint:
        return {}
    return state


@contextlib.contextmanager
def _staged(path: Path) -> Iterator:
    """Open the place the next state is written **before** anything is spent; yields the writer.

    Called with the directory locked, so the one staged name has one writer.
    """
    staged = path.with_name(path.name + STAGED_SUFFIX)
    try:
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    except OSError as error:
        raise SignInError(
            f"unreachable: a renewed sign-in could not be kept in {path.parent}: {error}"
        ) from error

    def keep(state: Mapping[str, object]) -> None:
        with open(descriptor, "w", encoding="utf-8", closefd=False) as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(descriptor)
        os.replace(staged, path)
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    try:
        yield keep
    finally:
        os.close(descriptor)
        with contextlib.suppress(OSError):  # it is gone once kept
            staged.unlink()


def revoke(config: McpOAuth, timeout: float) -> bool:
    """Revoke this sign-in at its authorization server and forget it here.

    ``True`` when the server revoked it, ``False`` when it has no revocation endpoint: the tokens are
    forgotten here and the grant stands until the account's owner removes it at the service. Any other
    failure raises with the tokens kept, so it can be tried again.
    """
    if config.refresh_token is None:
        raise SignInError("signed out: nobody has signed in to it, so there is nothing to revoke")
    with _locked(config.state.parent):
        state = read_state(config)
        if state.get("revoked"):
            return True
        refresh = state.get("refresh_token") or config.refresh_token.reveal()
        with oauth_http(timeout) as http, _staged(config.state) as keep:
            metadata = authorization_server(http, config.issuer)
            supported = bool(metadata.get("revocation_endpoint"))
            if supported:
                url = endpoint(metadata, "revocation_endpoint")
                revoke_token(http, url, config.client, refresh, "refresh_token")
                if state.get("access_token"):
                    # The refresh token's end is the sign-in's; a server may not take this one.
                    with contextlib.suppress(SignInError):
                        revoke_token(
                            http, url, config.client, state["access_token"], "access_token"
                        )
            keep({"sign_in": config.fingerprint, "revoked": True})
    return supported


def status(config: McpOAuth) -> str:
    """What is known of a sign-in without asking anyone: ``signed_in``, ``signed_out``, ``revoked``."""
    if config.refresh_token is None:
        return "signed_out"
    return "revoked" if read_state(config).get("revoked") else "signed_in"


class BearerAuth(httpx.Auth):
    """Sends a sign-in's access token, and renews it once when the server says it has ended.

    A ``401`` means the request was not acted on, so sending it again repeats nothing.
    """

    def __init__(self, sign_in: SignIn) -> None:
        self._sign_in = sign_in

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        config = self._sign_in.config
        token = self._sign_in.access_token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            token = self._sign_in.access_token(refused=token)
            request.headers["Authorization"] = f"Bearer {token}"
            response = yield request
            if response.status_code == 401:
                raise SignInError(
                    f"refused: {config.url} does not accept a newly renewed access token. "
                    f"{config.remedy}"
                )
        if response.status_code == 403:
            challenge = bearer_challenge(response)
            if challenge.get("error") == "insufficient_scope":
                raise SignInError(
                    f"refused: the sign-in does not cover this; it needs the scope "
                    f"{challenge.get('scope', '(not named)')!r}"
                )
