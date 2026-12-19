"""``basecradle-harness-mcp-oauth``: sign in to a hosted MCP server once, or revoke that sign-in.

The half of `_mcp_oauth` a person takes part in (issue #1123).

``sign-in <name> <url>`` runs where a browser is, on any machine, and needs no config home. It finds
the server's authorization server the way the MCP specification says (the server's own ``401``, its
protected resource metadata, the authorization server's metadata), gets a client identity, opens the
approval page with PKCE, takes the redirect on ``127.0.0.1``, and trades the code for a refresh token.
The person approving needs nothing but the account.

**What it writes to stdout is ``NAME=value`` lines and nothing else**, so it can be piped straight to
where the secret will live. Everything it says to a person goes to stderr, a browser helper's chatter
included (`_stdout_alone`), and it refuses to start with a terminal on stdout, because the token would
then be shown. The access token it was given along the way is not written: a wake gets its own.

The client identity follows the specification's order: one registered beforehand (``--client-id``, with
the ``--issuer`` it was registered at, because its secret is sent to whichever authorization server the
MCP server names, and that must be no other), a
Client ID Metadata Document (``--client-metadata-url``, when the server takes one), then dynamic
registration. That document has to be published at an https address by whoever runs the client, and
this package publishes none, so out of the box it registers.

``revoke <name>`` runs where the agent is, as the agent's user, because the live refresh token is
there and nowhere else: the provisioned one was spent by the first renewal.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import html
import os
import queue
import re
import secrets
import sys
import threading
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import IO
from urllib.parse import parse_qs, urlsplit

import httpx

from basecradle_harness._mcp import _PROTOCOL_VERSION, _timeout_from_env, load_mcp_configs_report
from basecradle_harness._mcp_oauth import (
    AUTH_METHODS,
    COMMAND,
    ClientIdentity,
    SignInError,
    access_token,
    authorization_server,
    bearer_challenge,
    covers,
    endpoint,
    env_name,
    fetch_document,
    is_credential,
    is_secure,
    oauth_http,
    parse_url,
    refusal,
    request_tokens,
    revoke,
    revoke_token,
    send,
    strings,
    well_known,
)
from basecradle_harness._observability import install_log_handler
from basecradle_harness._secret import Secret
from basecradle_harness._version import __version__

#: How long the person has to approve.
APPROVAL_SECONDS = 600.0

_CALLBACK = "/callback"
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")


@dataclass(frozen=True)
class Discovery:
    """What a server says about signing in to it, found from its URL alone."""

    resource: str
    scopes: tuple[str, ...] | None
    metadata: dict


def discover(http: httpx.Client, url: str) -> Discovery:
    """Find `url`'s authorization server: its ``401``, its resource metadata, the server's metadata.

    The scopes are the ones the ``401`` names, else all the resource metadata lists, which is the
    specification's order; ``None`` when the server says nothing of scopes.
    """
    hello = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "basecradle-harness", "version": __version__},
        },
    }
    accept = {"Accept": "application/json, text/event-stream"}
    try:
        # Streamed, because only the status and the headers are wanted and a body may never end.
        with http.stream("POST", url, json=hello, headers=accept) as response:
            challenge = bearer_challenge(response) if response.status_code == 401 else {}
            answered = response.status_code
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as error:
        raise SignInError(f"unreachable: {url}: {error}") from error

    if "resource_metadata" in challenge:
        places = [challenge["resource_metadata"]]
    else:
        root = str(parse_url(url).copy_with(path="/"))
        places = [well_known(at, "oauth-protected-resource") for at in (url, root)]
    for place in dict.fromkeys(places):
        resource_metadata = fetch_document(http, place)
        if resource_metadata is not None:
            break
    else:
        raise SignInError(
            f"refused: {url} answered HTTP {answered} and publishes no protected resource metadata, "
            "so it does not say how to sign in"
        )

    resource = resource_metadata.get("resource")
    if not isinstance(resource, str) or not covers(resource, url):
        raise SignInError(f"refused: {url} describes itself as another resource, {resource!r}")
    issuers = strings(resource_metadata, "authorization_servers")
    if not issuers:
        raise SignInError(f"refused: {url} names no authorization server")
    metadata = authorization_server(http, issuers[0])
    if "S256" not in (strings(metadata, "code_challenge_methods_supported") or ()):
        raise SignInError(f"refused: the authorization server {issuers[0]} does not offer PKCE")

    named = tuple(challenge.get("scope", "").split())
    scopes = named or strings(resource_metadata, "scopes_supported") or None
    return Discovery(resource=resource, scopes=scopes, metadata=metadata)


def requested_scopes(asked: Sequence[str] | None, found: Discovery) -> tuple[str, ...] | None:
    """The scopes to ask for: the operator's, else what the server offers.

    ``offline_access`` joins either when the authorization server has it, because without it some
    servers issue no refresh token, and a sign-in that cannot be renewed is of no use to a wake.
    """
    scopes = tuple(dict.fromkeys(asked)) if asked else found.scopes
    if scopes is None or "offline_access" in scopes:
        return scopes
    known = strings(found.metadata, "scopes_supported") or ()
    return (*scopes, "offline_access") if "offline_access" in known else scopes


def identify(
    http: httpx.Client,
    found: Discovery,
    redirect_uri: str,
    scopes: tuple[str, ...] | None,
    *,
    registered: ClientIdentity | None = None,
    metadata_url: str | None = None,
) -> ClientIdentity:
    """Who this client is here, in the specification's order (see the module)."""
    metadata = found.metadata
    offered = strings(metadata, "token_endpoint_auth_methods_supported")
    if registered is not None:
        if registered.secret is None:
            return registered
        post_only = offered and "client_secret_basic" not in offered
        method = "client_secret_post" if post_only else "client_secret_basic"
        return ClientIdentity(registered.client_id, registered.secret, method)
    if metadata_url and metadata.get("client_id_metadata_document_supported") is True:
        return ClientIdentity(metadata_url)
    if not metadata.get("registration_endpoint"):
        raise SignInError(
            f"refused: the authorization server {metadata['issuer']} does not register clients by "
            "itself. Register one with the service, then give its id with --client-id"
        )
    url = endpoint(metadata, "registration_endpoint")
    wanted = ("none", "client_secret_basic", "client_secret_post")
    method = next((m for m in wanted if not offered or m in offered), "none")
    document = {
        "client_name": "BaseCradle Harness",
        "client_uri": "https://github.com/basecradle/basecradle-harness",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        "application_type": "native",
    }
    if scopes:
        document["scope"] = " ".join(scopes)
    response = send(http, "POST", url, json=document)
    if not response.is_success:
        raise SignInError(f"refused: registering this client, {url} said {refusal(response)}")
    try:
        issued = response.json()
        client_id = issued["client_id"]
    except (ValueError, KeyError, TypeError):
        client_id = None
    if not is_credential(client_id):
        raise SignInError(f"refused: registering this client, {url} issued no usable client_id")
    secret = issued.get("client_secret")
    if not secret:
        return ClientIdentity(client_id)
    if not is_credential(secret):
        raise SignInError(f"refused: registering this client, {url} issued an unusable secret")
    given = issued.get("token_endpoint_auth_method") or method
    if given not in AUTH_METHODS:
        raise SignInError(
            f"refused: registering this client, {url} asks it to prove itself by {given!r}, which "
            f"is none of {list(AUTH_METHODS)}"
        )
    if given == "none":
        return ClientIdentity(client_id)
    return ClientIdentity(client_id, Secret(secret), given)


class _Loopback:
    """The redirect's landing place: one page on ``127.0.0.1``, for as long as the sign-in lasts.

    Only a request carrying this sign-in's ``state`` is taken; anything else that finds the port is
    told so and changes nothing, so it can neither finish the sign-in nor end it.
    """

    def __init__(self, port: int) -> None:
        self.state = secrets.token_urlsafe(32)
        self._taken: queue.Queue[dict[str, str]] = queue.Queue()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 30  # a connection that says nothing is let go

            def do_GET(self) -> None:
                outer._answer(self)

            def log_message(self, format: str, *args: object) -> None:
                """Says nothing: the request line carries the authorization code."""

        try:
            # Threads, because a browser may open a connection ahead of time and say nothing on it.
            self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError as error:
            raise SignInError(f"unreachable: 127.0.0.1:{port} cannot be used: {error}") from error
        self._server.daemon_threads = True
        self.redirect_uri = f"http://127.0.0.1:{self._server.server_address[1]}{_CALLBACK}"

    def __enter__(self) -> _Loopback:
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _answer(self, request: BaseHTTPRequestHandler) -> None:
        target = urlsplit(request.path)
        if target.path != _CALLBACK:
            return self._say(request, 404, "There is nothing here.")
        given = parse_qs(target.query, keep_blank_values=True)
        state = given.get("state", [""])
        repeated = any(len(values) > 1 for values in given.values())
        if repeated or not hmac.compare_digest(state[0].encode(), self.state.encode()):
            return self._say(request, 400, "This is not the sign-in that is waiting.")
        self._taken.put({key: values[0] for key, values in given.items()})
        if "error" in given:
            return self._say(request, 200, "The sign-in was not approved. You can close this page.")
        return self._say(request, 200, "Approved. You can close this page.")

    @staticmethod
    def _say(request: BaseHTTPRequestHandler, status: int, words: str) -> None:
        body = f"<!doctype html><title>Sign-In</title><p>{html.escape(words)}</p>".encode()
        request.send_response(status)
        request.send_header("Content-Type", "text/html; charset=utf-8")
        request.send_header("Content-Length", str(len(body)))
        request.send_header("Cache-Control", "no-store")
        request.end_headers()
        request.wfile.write(body)

    def wait(self, seconds: float) -> dict[str, str]:
        try:
            return self._taken.get(timeout=seconds)
        except queue.Empty:
            raise SignInError(
                f"unreachable: nobody approved the sign-in within {seconds / 60:.0f} minutes"
            ) from None


def authorization_code(answer: dict[str, str], metadata: dict) -> str:
    """The code out of a redirect, once it is known to be this authorization server's (RFC 9207).

    The issuer is compared **first**, exactly as written, and an answer from another server is not
    even quoted: neither its code nor its error is this sign-in's.
    """
    issuer = answer.get("iss")
    if issuer is None:
        if metadata.get("authorization_response_iss_parameter_supported") is True:
            raise SignInError(
                "refused: the redirect did not say which authorization server sent it"
            )
    elif issuer != metadata["issuer"]:
        raise SignInError("refused: the redirect came from another authorization server")
    if "error" in answer:
        words = [answer["error"], answer.get("error_description", "")]
        raise SignInError(
            f"refused: the sign-in was not approved: {': '.join(filter(None, words))}"
        )
    if not answer.get("code"):
        raise SignInError("refused: the redirect carried no authorization code")
    return answer["code"]


_MAY_STAND = (
    "The approval may already stand at the service. The account's owner can remove it there."
)


def _withdrawn(revoked: bool) -> str:
    """What became of an approval whose sign-in is not being kept."""
    if revoked:
        return "What was approved has been revoked at the service."
    return (
        "What was approved could NOT be revoked, so it stands at the service until the account's "
        "owner removes it there."
    )


def sign_in(
    name: str,
    url: str,
    *,
    scopes: Sequence[str] | None = None,
    registered: ClientIdentity | None = None,
    issuer: str | None = None,
    metadata_url: str | None = None,
    port: int = 0,
    show: Callable[[str], None],
    open_page: Callable[[str], object],
    timeout: float = 30.0,
    approval: float = APPROVAL_SECONDS,
) -> tuple[list[tuple[str, str]], Callable[[], bool]]:
    """Sign in to the server at `url`: the ``(NAME, value)`` pairs, and what undoes the sign-in.

    `show` is told what the person needs to read and `open_page` is given the approval page's address.
    `issuer`, when given, is the only authorization server this may be. The second value revokes what
    was issued, for a caller that could not put it anywhere, and says whether the service took that.
    """
    if not is_secure(url):
        raise SignInError(f"refused: {url} is not https")
    with oauth_http(timeout) as http, _Loopback(port) as loopback:
        found = discover(http, url)
        metadata = found.metadata
        if issuer is not None and metadata["issuer"] != issuer:
            raise SignInError(
                f"refused: {url} now signs in at {metadata['issuer']}, and this client is "
                f"registered at {issuer}"
            )
        asked = requested_scopes(scopes, found)
        client = identify(
            http,
            found,
            loopback.redirect_uri,
            asked,
            registered=registered,
            metadata_url=metadata_url,
        )
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode()).digest()
        query = {
            "response_type": "code",
            "client_id": client.client_id,
            "redirect_uri": loopback.redirect_uri,
            "state": loopback.state,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "resource": found.resource,
        }
        if asked:
            query["scope"] = " ".join(asked)
            if "offline_access" in asked:
                query["prompt"] = (
                    "consent"  # OpenID Connect issues offline access on no other terms
                )
        page = parse_url(endpoint(metadata, "authorization_endpoint")).copy_merge_params(query)
        if not is_secure(str(page)):
            raise SignInError(f"refused: the approval page {page.host} is not https")
        show(f"Server:               {found.resource}")
        show(f"Authorization server: {metadata['issuer']}")
        show(f"Asking for:           {' '.join(asked) if asked else 'what the server decides'}")
        show("Approve the sign-in in the browser, as the account it is for. The page's address:")
        show(str(page))
        open_page(str(page))
        code = authorization_code(loopback.wait(approval), metadata)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": loopback.redirect_uri,
            "code_verifier": verifier,
            "resource": found.resource,
        }
        try:
            body = request_tokens(http, endpoint(metadata, "token_endpoint"), client, form)
        except SignInError:  # the code is sent, and what it bought is not in hand
            show(_MAY_STAND)
            raise

    def undo() -> bool:
        """Revoke what this sign-in was issued; whether the service said it is gone."""
        issued = [(body.get(kind), kind) for kind in ("refresh_token", "access_token")]
        token, kind = next(((t, k) for t, k in issued if isinstance(t, str) and t), ("", ""))
        if not token or not metadata.get("revocation_endpoint"):
            return False
        try:
            with oauth_http(timeout) as http:
                place = endpoint(metadata, "revocation_endpoint")
                revoke_token(http, place, client, token, kind)
        except (SignInError, KeyboardInterrupt) as error:
            show(str(error) or "Stopped.")
            return False
        return True

    try:
        access_token(body)
        if not is_credential(body.get("refresh_token")):
            raise SignInError(
                "refused: the authorization server issued no usable refresh token, so a wake could not "
                "renew this sign-in"
            )
    except SignInError:
        show(_withdrawn(undo()))
        raise
    granted = body.get("scope")
    if isinstance(granted, str) and asked and set(granted.split()) != set(asked):
        show(f"Granted:              {granted}")
    values = {
        "issuer": metadata["issuer"],
        "resource": found.resource,
        "client_id": client.client_id,
        "refresh_token": body["refresh_token"],
    }
    if client.secret is not None:
        values["client_secret"] = client.secret.reveal()
        values["token_endpoint_auth_method"] = client.method
    return [(env_name(name, key), value) for key, value in values.items()], undo


# --- the command ----------------------------------------------------------------


@contextlib.contextmanager
def _stdout_alone() -> Iterator[IO[str]]:
    """The real stdout, with everything else this process or its children print sent to stderr."""
    sys.stdout.flush()
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as out:
        os.dup2(2, 1)
        yield out


def _show(text: str) -> None:
    """A line for the person, on stderr; a server's text in it cannot steer their terminal."""
    print("".join(c if c.isprintable() else " " for c in text), file=sys.stderr, flush=True)


def _run_sign_in(args: argparse.Namespace) -> int:
    if not _NAME.fullmatch(args.name):
        _show(f"{args.name!r} is not a usable name: letters, digits, '-' and '_', a letter first.")
        return 2
    if os.isatty(1):
        _show(
            "stdout is a terminal, and this command writes a secret to it. Pipe it to where the "
            "sign-in will live."
        )
        return 2
    registered = None
    if args.client_id and not args.issuer:
        _show("--client-id needs --issuer: the authorization server that client is registered at.")
        return 2
    if args.client_id:
        secret = os.environ.get(args.client_secret_env, "") if args.client_secret_env else ""
        if args.client_secret_env and not secret:
            _show(f"{args.client_secret_env} is not set.")
            return 2
        registered = ClientIdentity(args.client_id, Secret(secret) if secret else None)
    with _stdout_alone() as out:
        lines, undo = sign_in(
            args.name,
            args.url,
            scopes=args.scope,
            registered=registered,
            issuer=args.issuer,
            metadata_url=args.client_metadata_url,
            port=args.port,
            show=_show,
            open_page=(lambda page: None) if args.no_browser else webbrowser.open,
        )
        try:
            out.writelines(f"{name}={value}\n" for name, value in lines)
            out.flush()
        except (OSError, KeyboardInterrupt) as error:
            # First, so closing `out` has nowhere to fail: what it still holds goes nowhere.
            os.dup2(os.open(os.devnull, os.O_WRONLY), out.fileno())
            _show(f"The sign-in could not be written to stdout ({str(error) or 'stopped'}).")
            _show(_withdrawn(undo()))
            return 1
    _show(f"Signed in. Wrote {', '.join(name for name, _ in lines)}.")
    return 0


def _run_revoke(args: argparse.Namespace) -> int:
    configs, rejected = load_mcp_configs_report(args.config_home)
    for stem, reason in rejected:
        if stem == args.name:
            _show(reason)
            return 1
    config = next((c.oauth for c in configs if c.name == args.name and c.oauth), None)
    if config is None:
        _show(f"No MCP server named {args.name!r} signs in with OAuth here.")
        return 1
    if revoke(config, _timeout_from_env()):
        _show(f"Revoked the sign-in to {config.url}.")
        return 0
    _show(
        f"{config.issuer} has no revocation endpoint. The sign-in to {config.url} is forgotten here, "
        "and it stands at the service until the account's owner removes it there."
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    """The ``basecradle-harness-mcp-oauth`` entrypoint. Exit 0 done, 1 not done, 2 not started."""
    parser = argparse.ArgumentParser(
        prog=COMMAND, description="Sign in to a hosted MCP server with OAuth, or revoke a sign-in."
    )
    parser.add_argument("--version", action="version", version=f"{COMMAND} {__version__}")
    commands = parser.add_subparsers(required=True, metavar="{sign-in,revoke}")

    one = commands.add_parser(
        "sign-in",
        help="approve once in a browser; writes NAME=value lines to stdout, which must be a pipe",
        description="Run where a browser is. The account's owner approves once; the refresh token "
        "and what a wake needs to use it are written to stdout as NAME=value lines.",
    )
    one.add_argument("name", help="the server's name, as in mcp/<name>.json")
    one.add_argument("url", help="the server's URL")
    one.add_argument(
        "--scope",
        action="append",
        metavar="SCOPE",
        help="ask for this scope; repeat it for more. Default: all the server offers",
    )
    one.add_argument("--client-id", help="a client registered with the service beforehand")
    one.add_argument(
        "--issuer",
        metavar="URL",
        help="the only authorization server to sign in at; required with --client-id",
    )
    one.add_argument(
        "--client-secret-env",
        metavar="VAR",
        help="the environment variable holding that client's secret",
    )
    one.add_argument(
        "--client-metadata-url",
        metavar="URL",
        help="a published Client ID Metadata Document, used when the server takes one",
    )
    one.add_argument(
        "--port",
        type=int,
        default=0,
        help="the 127.0.0.1 port the browser returns to, when the client was registered with one",
    )
    one.add_argument(
        "--no-browser", action="store_true", help="show the page's address without opening it"
    )
    one.set_defaults(run=_run_sign_in)

    end = commands.add_parser(
        "revoke",
        help="revoke an agent's sign-in at the service; run it as the agent",
        description="Run where the agent is, as its user. Revokes the sign-in at the service and "
        "forgets it, so later wakes load without the server.",
    )
    end.add_argument("name", help="the server's name, as in mcp/<name>.json")
    end.add_argument("--config-home", help="the agent's config home, when it is not the default")
    end.set_defaults(run=_run_revoke)

    args = parser.parse_args(argv)
    install_log_handler()
    try:
        return args.run(args)
    except SignInError as error:
        _show(str(error))
        return 1
    except KeyboardInterrupt:
        _show("Stopped.")
        if args.run is _run_sign_in:
            _show(_MAY_STAND)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
