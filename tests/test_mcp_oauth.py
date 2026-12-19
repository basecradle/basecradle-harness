"""A hosted MCP server that signs in with OAuth: one approval, then every wake is signed in (#1123).

Everything here talks to a real HTTP server on ``127.0.0.1`` (`Service`) that behaves as the MCP
authorization specification says: it answers an unsigned request with ``401`` and its metadata, checks
PKCE and the resource, **spends a refresh token on each use and revokes the whole sign-in when a spent
one comes back**, lets access tokens end, and takes revocations. No mock defines the facts it checks.

The failure these are built against is an agent that works for one wake and is locked out on the next.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit

import httpx
import pytest

from basecradle_harness import _mcp_oauth, load_mcp_tools
from basecradle_harness._mcp import load_mcp_configs_report
from basecradle_harness._mcp_oauth import ClientIdentity, SignInError, covers, is_secure, status
from basecradle_harness._mcp_sign_in import discover, main, sign_in
from basecradle_harness._secret import Secret, credential_in
from basecradle_harness._wake import resolved_config
from tests.conftest import child_env
from tests.test_wake import wake_env  # noqa: F401 - fixture

SCOPES = ["library:read", "credits:spend"]


class Service:
    """A hosted MCP server and its authorization server, on one loopback port."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.calls: list[dict] = []  # every tools/call that was acted on
        self.forms: list[dict] = []  # every form the token endpoint was sent
        self.revoked: list[str] = []
        self.registrations: list[dict] = []
        self.authorizations: list[dict] = []
        self.codes: dict[str, dict] = {}
        self.grants: dict[str, dict] = {}  # grant id → {"refresh", "access", "dead"}
        self.spent: dict[str, str] = {}
        self._count = 0
        self._lock = threading.Lock()
        # How this service behaves, changed by a test.
        self.rotates = True
        self.token_form = "refresh-token-{:04d}"
        self.lifetime: object = 3600
        self.issues_refresh = True
        self.token_status: int | None = None
        self.token_delay = 0.0
        self.answer_overrides: dict[str, object] = {}  # what a token answer says instead
        self.revoke_status = 200
        self.revoke_delay = 0.0
        self.client_secret: str | None = None
        self.issued_method = "client_secret_basic"
        self.deny: str | None = None
        self.iss: str | None = None  # what the redirect claims; None = says nothing
        self.needs_scope: str | None = None
        self.overrides: dict[str, object] = {}  # authorization server metadata
        self.resource_overrides: dict[str, object] = {}
        self.challenge_names_metadata = True

        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                service._handle(self, "GET", b"")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                service._handle(self, "POST", self.rfile.read(length))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.url = f"{self.origin}/mcp"
        self.issuer = f"{self.origin}/auth"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # --- what a test does to it

    def grant(self) -> str:
        """A sign-in already approved: its refresh token."""
        with self._lock:
            return self._issue(f"grant-{len(self.grants)}")["refresh_token"]

    def end_access_tokens(self) -> None:
        for grant in self.grants.values():
            grant["access"] = None

    def revoke_everything(self) -> None:
        for grant in self.grants.values():
            grant["dead"] = True

    def hits(self, path: str) -> int:
        return sum(1 for _method, seen in self.requests if seen == path)

    # --- how it behaves

    def _issue(self, grant_id: str) -> dict:
        self._count += 1
        grant = self.grants.setdefault(grant_id, {"refresh": None, "dead": False})
        if self.rotates or grant["refresh"] is None:
            if grant["refresh"]:
                self.spent[grant["refresh"]] = grant_id
            grant["refresh"] = self.token_form.format(self._count)
        grant["access"] = f"access-token-{self._count:04d}"
        body = {"access_token": grant["access"], "token_type": "Bearer"}
        if self.lifetime is not None:
            body["expires_in"] = self.lifetime
        if self.issues_refresh and (self.rotates or len(self.forms) < 2):
            body["refresh_token"] = grant["refresh"]
        return body

    def _handle(self, request, method: str, body: bytes) -> None:
        target = urlsplit(request.path)
        self.requests.append((method, target.path))
        try:
            route = {
                "/mcp": self._mcp,
                "/.well-known/oauth-protected-resource/mcp": self._resource,
                "/.well-known/oauth-authorization-server/auth": self._metadata,
                "/auth/authorize": self._authorize,
                "/auth/token": self._token,
                "/auth/register": self._register,
                "/auth/revoke": self._revoke,
            }[target.path]
        except KeyError:
            return self._send(request, 404, {})
        route(request, body if method == "POST" else target.query.encode())

    def _send(self, request, code: int, body: object, **headers: str) -> None:
        raw = json.dumps(body).encode()
        request.send_response(code)
        request.send_header("Content-Type", "application/json")
        request.send_header("Content-Length", str(len(raw)))
        for name, value in headers.items():
            request.send_header(name.replace("_", "-"), value)
        request.end_headers()
        request.wfile.write(raw)

    def _mcp(self, request, body: bytes) -> None:
        sent = (request.headers.get("Authorization") or "").removeprefix("Bearer ")
        live = any(sent and g["access"] == sent and not g["dead"] for g in self.grants.values())
        message = json.loads(body)
        if not live:
            where = f'{self.origin}/.well-known/oauth-protected-resource/mcp"'
            named = f' resource_metadata="{where}' if self.challenge_names_metadata else ""
            return self._send(request, 401, {}, WWW_Authenticate=f"Bearer{named}")
        method = message["method"]
        if method == "tools/call" and self.needs_scope:
            challenge = f'Bearer error="insufficient_scope", scope="{self.needs_scope}"'
            return self._send(request, 403, {}, WWW_Authenticate=challenge)
        result: dict = {}
        if method == "tools/list":
            result = {"tools": [{"name": "credits", "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            self.calls.append(message["params"])
            result = {"content": [{"type": "text", "text": "2500 credits"}]}
        self._send(request, 200, {"jsonrpc": "2.0", "id": message.get("id"), "result": result})

    def _resource(self, request, _body) -> None:
        document = {
            "resource": self.url,
            "authorization_servers": [self.issuer],
            "scopes_supported": SCOPES,
        }
        self._send(request, 200, {**document, **self.resource_overrides})

    def _metadata(self, request, _body) -> None:
        document = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "registration_endpoint": f"{self.issuer}/register",
            "revocation_endpoint": f"{self.issuer}/revoke",
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
            "scopes_supported": [*SCOPES, "offline_access"],
        }
        merged = {**document, **self.overrides}
        self._send(request, 200, {k: v for k, v in merged.items() if v is not None})

    def _register(self, request, body: bytes) -> None:
        self.registrations.append(json.loads(body))
        issued = {"client_id": "client-0001"}
        if self.client_secret:
            issued["client_secret"] = self.client_secret
            issued["token_endpoint_auth_method"] = self.issued_method
        self._send(request, 201, issued)

    def _authorize(self, request, query: bytes) -> None:
        """The person approves the moment the page opens."""
        asked = dict(parse_qsl(query.decode()))
        self.authorizations.append(asked)
        answer = {"state": asked["state"]}
        if self.iss is not None:
            answer["iss"] = self.iss
        if self.deny:
            answer |= {"error": self.deny, "error_description": "The owner said no."}
        else:
            self._count += 1
            code = f"code-{self._count}"
            self.codes[code] = asked
            answer["code"] = code
        self._send(request, 302, {}, Location=f"{asked['redirect_uri']}?{urlencode(answer)}")

    def _token(self, request, body: bytes) -> None:
        form = dict(parse_qsl(body.decode()))
        form["_authorization"] = request.headers.get("Authorization") or ""
        with self._lock:
            self.forms.append(form)
            if self.token_status is not None:
                # A 5xx is an outage even when it carries an OAuth error; a firewall's 403 has none.
                body = {"error": "server_error"} if self.token_status >= 500 else {}
                return self._send(request, self.token_status, body)
            answer = {**self._granted(form), **self.answer_overrides}
        time.sleep(self.token_delay)
        self._send(request, 400 if "error" in answer else 200, answer)

    def _granted(self, form: dict) -> dict:
        refused = {"error": "invalid_grant", "error_description": "Token is not active."}
        if form.get("resource") != self.url:
            return {"error": "invalid_target"}
        if form["grant_type"] == "authorization_code":
            asked = self.codes.pop(form["code"], None)
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if asked is None or asked["code_challenge"] != challenge:
                return refused
            if asked["redirect_uri"] != form["redirect_uri"]:
                return refused
            return self._issue(f"grant-{len(self.grants)}")
        token = form["refresh_token"]
        if token in self.spent:  # a spent token came back: a server ends the whole sign-in
            self.grants[self.spent[token]]["dead"] = True
            return refused
        for grant_id, grant in self.grants.items():
            if grant["refresh"] == token and not grant["dead"]:
                return self._issue(grant_id)
        return refused

    def _revoke(self, request, body: bytes) -> None:
        token = dict(parse_qsl(body.decode()))["token"]
        time.sleep(self.revoke_delay)
        if self.revoke_status != 200:
            return self._send(request, self.revoke_status, {"error": "temporarily_unavailable"})
        self.revoked.append(token)
        for grant in self.grants.values():
            if grant["refresh"] == token:
                grant["dead"] = True
        self._send(request, 200, {})


@pytest.fixture
def service():
    running = Service()
    yield running
    running.close()


@pytest.fixture
def home(tmp_path):
    return tmp_path / "config"


def provision(home, service, refresh_token: str | None = None, **changes) -> dict:
    """Write ``mcp/suno.json`` as a provisioner does, for a sign-in already approved."""
    oauth = {
        "issuer": service.issuer,
        "resource": service.url,
        "client_id": "client-0001",
        "refresh_token": refresh_token or service.grant(),
        **changes,
    }
    write(home, {"url": service.url, "oauth": oauth})
    return oauth


def write(home, body: dict) -> None:
    (home / "mcp").mkdir(parents=True, exist_ok=True)
    (home / "mcp" / "suno.json").write_text(json.dumps(body))


class Wake:
    """One wake's MCP load: its tools, and why a server is not among them."""

    def __init__(self, home) -> None:
        self.resolution = load_mcp_tools(home, timeout=5)

    @property
    def reason(self) -> str:
        assert not self.resolution.tools
        ((_name, reason),) = self.resolution.skipped
        return reason

    def call(self) -> str:
        (tool,) = self.resolution.tools
        assert tool.name == "suno__credits"
        return tool.run()


def state_file(home):
    (path,) = (home / "mcp-oauth").glob("*.json")
    return path


def state_of(home) -> dict:
    return json.loads(state_file(home).read_text())


# --- every wake is signed in ------------------------------------------------------------------


def test_a_sign_in_outlives_its_first_renewal_wake_after_wake(home, service):
    """The lockout this is designed against: the provisioned token is spent by the first wake, and
    every later wake, each after the last access token has ended, still signs in."""
    provisioned = provision(home, service)["refresh_token"]
    for _ in range(4):
        assert Wake(home).call() == "2500 credits"
        service.end_access_tokens()
    sent = [form["refresh_token"] for form in service.forms]
    assert sent[0] == provisioned
    assert len(set(sent)) == len(sent), "a spent refresh token was sent again"
    assert not any(grant["dead"] for grant in service.grants.values())


def test_a_live_access_token_is_shared_by_wakes_rather_than_renewed_by_each(home, service):
    provision(home, service)
    for _ in range(3):
        assert Wake(home).call() == "2500 credits"
    assert len(service.forms) == 1


def test_the_kept_token_is_the_agents_alone_and_leaves_nothing_staged(home, service):
    provision(home, service)
    Wake(home)
    folder = home / "mcp-oauth"
    (kept,) = folder.iterdir()
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert kept.stat().st_size < 1024  # the space reserved for it was given back
    assert (home / "mcp" / "suno.json").read_text().count("refresh-token-0001") == 1


def test_a_token_that_ends_inside_a_wake_is_renewed_once_and_the_call_made_once(home, service):
    provision(home, service)
    wake = Wake(home)
    service.end_access_tokens()
    assert wake.call() == "2500 credits"
    assert len(service.forms) == 2
    assert len(service.calls) == 1


def test_a_token_is_renewed_before_it_is_refused_when_its_end_is_known(home, service, monkeypatch):
    provision(home, service)
    wake = Wake(home)
    late = time.time() + 3590
    monkeypatch.setattr(_mcp_oauth.time, "time", lambda: late)
    before = service.hits("/mcp")
    assert wake.call() == "2500 credits"
    assert len(service.forms) == 2
    assert service.hits("/mcp") == before + 1


@pytest.mark.parametrize("lifetime", [None, "3600", 5, -1, "soon"])
def test_any_stated_lifetime_signs_in_without_renewing_on_every_request(home, service, lifetime):
    service.lifetime = lifetime
    provision(home, service)
    assert Wake(home).call() == "2500 credits"
    assert len(service.forms) == 1


def test_a_server_that_does_not_rotate_keeps_the_one_token(home, service):
    service.rotates = False
    provisioned = provision(home, service)["refresh_token"]
    for _ in range(3):
        assert Wake(home).call() == "2500 credits"
        service.end_access_tokens()
    assert {form["refresh_token"] for form in service.forms} == {provisioned}


def test_a_new_sign_in_in_the_config_replaces_the_kept_one(home, service):
    provision(home, service)
    Wake(home)
    service.revoke_everything()
    again = provision(home, service)["refresh_token"]
    assert Wake(home).call() == "2500 credits"
    assert service.forms[-1]["refresh_token"] == again


def test_processes_renewing_at_once_spend_the_token_once(home, service):
    provision(home, service)
    service.token_delay = 0.2
    wakes: list[Wake] = []
    threads = [threading.Thread(target=lambda: wakes.append(Wake(home))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [wake.call() for wake in wakes] == ["2500 credits"] * 4
    assert len(service.forms) == 1


_STOPPED_WAKE = """
import sys
from basecradle_harness import load_mcp_tools
from basecradle_harness._stop import WakeStopped, die, install
install()
try:
    load_mcp_tools(sys.argv[1], timeout=10)
except WakeStopped as stop:
    die(stop)
"""


def test_a_stop_during_a_renewal_keeps_the_new_token(home, service):
    """The server has spent the old token and not yet answered when the stop arrives."""
    provision(home, service)
    service.token_delay = 1.0
    child = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(_STOPPED_WAKE), str(home)], env=child_env()
    )
    deadline = time.monotonic() + 20
    while not service.forms and time.monotonic() < deadline:
        time.sleep(0.01)
    child.send_signal(signal.SIGTERM)
    assert child.wait(timeout=20) == -signal.SIGTERM
    service.token_delay = 0
    service.end_access_tokens()
    assert Wake(home).call() == "2500 credits"


# --- a sign-in that does not work costs the server, never the wake -------------------------------


def test_a_server_nobody_signed_in_to_is_absent_and_says_so(home, service, caplog):
    write(home, {"url": service.url, "oauth": {}})
    with caplog.at_level(logging.WARNING):
        reason = Wake(home).reason
    assert "signed out: nobody has signed in to it yet" in reason
    assert f"basecradle-harness-mcp-oauth sign-in suno {service.url}" in reason
    assert len(caplog.records) == 1
    assert service.requests == []
    assert not (home / "mcp-oauth").exists()


def test_an_empty_provisioned_value_is_a_server_nobody_signed_in_to(home, service):
    blank = {"issuer": "", "resource": "", "client_id": "", "refresh_token": ""}
    write(home, {"url": service.url, "oauth": blank})
    assert "signed out" in Wake(home).reason


def test_a_sign_in_revoked_at_the_service_is_refused_in_its_words(home, service, caplog):
    provision(home, service)
    service.revoke_everything()
    with caplog.at_level(logging.WARNING):
        reason = Wake(home).reason
    assert "refused: the authorization server said invalid_grant: Token is not active." in reason
    assert "basecradle-harness-mcp-oauth sign-in suno" in reason
    assert len(caplog.records) == 1


def test_a_sign_in_that_ends_inside_a_wake_fails_the_call_and_not_the_wake(home, service):
    provision(home, service)
    wake = Wake(home)
    service.revoke_everything()
    with pytest.raises(Exception, match="refused: the authorization server said invalid_grant"):
        wake.call()


def test_an_outage_is_not_a_refusal_and_the_next_wake_signs_in(home, service):
    provision(home, service)
    service.token_status = 503
    assert re.search(r"unreachable: \S+/token answered HTTP 503", Wake(home).reason)
    service.token_status = 403  # a firewall's, with no OAuth error: not the service's word
    reason = Wake(home).reason
    assert "unreachable" in reason and "has ended" not in reason
    service.token_status = None
    assert Wake(home).call() == "2500 credits"


def test_a_token_the_server_never_accepts_is_renewed_once_and_given_up(home, service, monkeypatch):
    provision(home, service)
    monkeypatch.setattr(
        service, "_mcp", lambda request, body: service._send(request, 401, {"error": "no"})
    )
    assert "does not accept a newly renewed access token" in Wake(home).reason
    assert len(service.forms) == 2


@pytest.mark.parametrize("fault", ["unreadable", "damaged", "empty"])
def test_a_kept_sign_in_that_cannot_be_read_spends_nothing(home, service, fault, capsys):
    """The provisioned token was spent long ago, and sending it again would end the live sign-in."""
    provision(home, service)
    Wake(home)
    service.end_access_tokens()
    kept = state_file(home)
    text = kept.read_text()
    if fault == "unreadable":
        kept.chmod(0)
    else:
        kept.write_text("{" if fault == "damaged" else "{}")
    ((config,), _rejected) = load_mcp_configs_report(home)
    assert status(config.oauth) == "unreadable"
    assert str(kept) in Wake(home).reason
    assert main(["revoke", "suno", "--config-home", str(home)]) == 1
    assert len(service.forms) == 1 and service.revoked == []

    kept.chmod(0o600)
    kept.write_text(text)
    assert Wake(home).call() == "2500 credits"


def test_a_wake_still_on_the_old_sign_in_never_touches_the_new_ones_token(home, service):
    provision(home, service)
    old = Wake(home)
    provision(home, service)
    Wake(home)  # spends the new sign-in's provisioned token
    service.end_access_tokens()
    assert old.call() == "2500 credits"
    service.end_access_tokens()
    assert Wake(home).call() == "2500 credits"
    assert not any(grant["dead"] for grant in service.grants.values())


def test_renaming_the_servers_file_keeps_its_sign_in(home, service):
    provision(home, service)
    Wake(home)
    service.end_access_tokens()
    (home / "mcp" / "suno.json").rename(home / "mcp" / "music.json")
    assert [tool.name for tool in Wake(home).resolution.tools] == ["music__credits"]
    assert not any(grant["dead"] for grant in service.grants.values())


_FULL_DISK = """
import resource, sys
from basecradle_harness import load_mcp_tools
resource.setrlimit(resource.RLIMIT_FSIZE, (0, resource.RLIM_INFINITY))  # opens files, writes none
((_name, reason),) = load_mcp_tools(sys.argv[1], timeout=10).skipped
assert "could not be kept" in reason, reason
"""


def test_a_full_disk_is_found_before_the_token_is_spent(home, service):
    provision(home, service)
    script = textwrap.dedent(_FULL_DISK)
    # Piped, because the limit would also refuse an stderr that is a file.
    child = subprocess.run(
        [sys.executable, "-c", script, str(home)],
        env=child_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert service.forms == []
    assert Wake(home).call() == "2500 credits"


@pytest.mark.parametrize(
    "answer, works",
    [
        ({"expires_in": 10**400}, True),
        ({"expires_in": ["soon"]}, True),
        ({"token_type": None}, True),
        ({"token_type": "mac"}, False),
        ({"access_token": None}, False),
        ({"access_token": "trailing-space "}, False),
        ({"access_token": None, "token_type": 7}, False),
    ],
)
def test_a_fault_in_the_rest_of_an_answer_never_costs_its_refresh_token(
    home, service, answer, works
):
    provision(home, service)
    service.answer_overrides = answer
    wake = Wake(home)
    if works:
        assert wake.call() == "2500 credits"
    else:
        assert "refused" in wake.reason and "trailing-space" not in wake.reason
    service.answer_overrides = {}
    service.end_access_tokens()
    assert Wake(home).call() == "2500 credits"
    assert not any(grant["dead"] for grant in service.grants.values())


@pytest.mark.parametrize("rotates", [True, False])
def test_a_refresh_token_with_a_space_in_it_is_kept_like_any_other(home, service, rotates):
    """RFC 6749 allows one. Judged unusable, it would be dropped and the spent token kept."""
    service.token_form, service.rotates = "refresh token {:04d} ", rotates
    provision(home, service)
    for grant in service.grants.values():  # a provisioned value is read without its outer spaces
        grant["refresh"] = grant["refresh"].strip()
    for _ in range(3):
        assert Wake(home).call() == "2500 credits"
        service.end_access_tokens()


def test_a_call_the_sign_in_does_not_cover_names_the_scope(home, service):
    provision(home, service)
    wake = Wake(home)
    service.needs_scope = "credits:spend"
    with pytest.raises(Exception, match="needs the scope 'credits:spend'"):
        wake.call()
    assert len(service.forms) == 1


def test_a_home_that_cannot_keep_the_new_token_never_spends_the_old_one(home, service):
    provision(home, service)
    folder = home / "mcp-oauth"
    folder.mkdir(mode=0o500)
    try:
        assert "could not be kept" in Wake(home).reason
    finally:
        folder.chmod(0o700)
    assert service.forms == []
    assert Wake(home).call() == "2500 credits"


def test_a_token_that_could_not_be_kept_still_serves_its_own_wake(
    home, service, monkeypatch, caplog
):
    provision(home, service)

    def full(*args):
        raise OSError("No space left on device")

    monkeypatch.setattr(_mcp_oauth.os, "replace", full)
    with caplog.at_level(logging.ERROR):
        wake = Wake(home)
        service.end_access_tokens()
        assert wake.call() == "2500 credits"
    assert "could not be kept" in caplog.records[0].getMessage()
    assert [record.levelname for record in caplog.records] == ["ERROR", "ERROR"]
    assert len({form["refresh_token"] for form in service.forms}) == 2


# --- where the credentials may go ----------------------------------------------------------------


def test_the_refresh_token_goes_to_no_server_but_the_one_that_issued_it(home, service):
    """The MCP server now names another authorization server; the token still goes to its issuer."""
    provision(home, service)
    service.resource_overrides = {"authorization_servers": ["https://attacker.example"]}
    assert Wake(home).call() == "2500 credits"
    assert service.hits("/.well-known/oauth-protected-resource/mcp") == 0


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"issuer": "https://honest.example"}, "names another one, 'https://honest.example'"),
        ({"token_endpoint": "http://auth.example/token"}, "http://auth.example/token is not https"),
        ({"token_endpoint": None}, "has no token_endpoint"),
    ],
)
def test_metadata_that_cannot_be_trusted_spends_nothing(home, service, overrides, reason):
    provision(home, service)
    service.overrides = overrides
    assert reason in Wake(home).reason
    assert service.forms == []


@pytest.mark.parametrize(
    "resource, url, covered",
    [
        ("https://h.example/mcp", "https://h.example/mcp", True),
        ("https://h.example", "https://h.example/mcp", True),
        ("https://H.example:443/mcp/", "https://h.example/mcp", True),
        ("https://h.example/mcp", "https://h.example/mcp-other", False),
        ("https://h.example/mcp", "https://h.example/", False),
        ("https://h.example/mcp", "https://other.example/mcp", False),
        ("http://h.example/mcp", "https://h.example/mcp", False),
        ("h.example", "https://h.example/mcp", False),
    ],
)
def test_a_token_is_for_its_resource_and_the_paths_under_it(resource, url, covered):
    assert covers(resource, url) is covered


@pytest.mark.parametrize(
    "url, secure",
    [
        ("https://h.example", True),
        ("http://127.0.0.1:8080/mcp", True),
        ("http://[::1]/mcp", True),
        ("http://h.example", False),
        ("http://127.0.0.1.h.example", False),
        ("ftp://127.0.0.1", False),
        ("nonsense", False),
    ],
)
def test_only_https_or_this_machine_is_ever_talked_to(url, secure):
    assert is_secure(url) is secure


_SIGNED_IN = {
    "issuer": "https://auth.example",
    "resource": "https://h.example/mcp",
    "client_id": "client-0001",
    "refresh_token": "refresh-token-0001",
}
_URL = "https://h.example/mcp"


@pytest.mark.parametrize(
    "body, reason",
    [
        ({"url": _URL, "oauth": True}, "must be an object of strings"),
        ({"url": _URL, "oauth": {"scope": ["a"]}}, "must be an object of strings"),
        ({"url": _URL, "oauth": {"refreshToken": "x"}}, "unknown keys ['refreshToken']"),
        ({"url": _URL, "oauth": {"refresh_token": "x"}}, "no issuer, resource, client_id"),
        ({"url": "https://moved.example/mcp", "oauth": _SIGNED_IN}, "does not cover"),
        ({"url": "http://h.example/mcp", "oauth": {}}, "must be reached over https"),
        ({"command": "uvx", "oauth": {}}, "is for a 'url' (http) server"),
        (
            {"url": _URL, "oauth": _SIGNED_IN, "headers": {"authorization": "Bearer x"}},
            "not both",
        ),
        (
            {
                "url": _URL,
                "oauth": {**_SIGNED_IN, "token_endpoint_auth_method": "client_secret_post"},
            },
            "need a client_secret",
        ),
        ({"mcpServers": {"suno": {"url": _URL}}, "oauth": {}}, "inside the server entry"),
    ],
)
def test_a_block_that_cannot_be_honored_rejects_the_file(home, body, reason):
    write(home, body)
    configs, ((_stem, said),) = load_mcp_configs_report(home)
    assert configs == []
    assert reason in said


# --- a server with static headers is untouched -----------------------------------------------------


def test_a_server_with_static_headers_behaves_exactly_as_before(home, service):
    """Its headers go out as written, a ``401`` is a failed handshake after one request, nothing is
    discovered, and nothing is kept, whatever the ``401`` offers."""
    service.grant()
    write(home, {"url": service.url, "headers": {"Authorization": "Bearer access-token-0001"}})
    assert Wake(home).call() == "2500 credits"
    assert {path for _method, path in service.requests} == {"/mcp"}

    service.requests.clear()
    service.end_access_tokens()
    assert Wake(home).reason.endswith(f"did not load: HTTP 401 from {service.url}")
    assert service.requests == [("POST", "/mcp")]
    assert not (home / "mcp-oauth").exists()


# --- the tokens are provisioned secrets ----------------------------------------------------------


def test_a_publish_carrying_any_of_the_tokens_is_refused(home, service):
    provision(home, service, client_secret="client-secret-0001")
    wake = Wake(home)
    kept = state_of(home)
    assert wake.resolution.tools
    assert credential_in("refresh-token-0001") == "SUNO_OAUTH_REFRESH_TOKEN"
    assert credential_in(f"see {kept['refresh_token']}") == "SUNO_OAUTH_REFRESH_TOKEN"
    assert credential_in(f"see {kept['access_token']}") == "SUNO_OAUTH_ACCESS_TOKEN"
    assert credential_in("client-secret-0001") == "SUNO_OAUTH_CLIENT_SECRET"
    assert credential_in("client-0001") is None


# --- the sign-in ------------------------------------------------------------------------------------


def approve(page: str) -> None:
    """The person, and their browser: open the page, follow it back."""
    httpx.get(page, follow_redirects=True)


def signed_in(service, **options) -> dict[str, str]:
    lines, _undo = sign_in(
        "suno", service.url, show=lambda text: None, open_page=approve, approval=10, **options
    )
    return dict(lines)


def provision_from(home, service, lines: dict[str, str]) -> None:
    """What a provisioner does with the lines: the part after the prefix, lower-cased, is the key."""
    oauth = {name.removeprefix("SUNO_OAUTH_").lower(): value for name, value in lines.items()}
    write(home, {"url": service.url, "oauth": oauth})


def test_one_approval_signs_in_every_wake_after_it(home, service):
    lines = signed_in(service)
    assert list(lines) == [
        "SUNO_OAUTH_ISSUER",
        "SUNO_OAUTH_RESOURCE",
        "SUNO_OAUTH_CLIENT_ID",
        "SUNO_OAUTH_REFRESH_TOKEN",
    ]
    provision_from(home, service, lines)
    for _ in range(3):
        assert Wake(home).call() == "2500 credits"
        service.end_access_tokens()
    assert len(service.authorizations) == 1


def test_what_is_asked_for_is_what_the_server_offers(service):
    signed_in(service)
    (asked,) = service.authorizations
    assert asked["scope"] == "library:read credits:spend offline_access"
    assert asked["resource"] == service.url
    assert asked["code_challenge_method"] == "S256"
    (registered,) = service.registrations
    assert registered["redirect_uris"] == [asked["redirect_uri"]]
    assert registered["application_type"] == "native"
    assert registered["token_endpoint_auth_method"] == "none"
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/callback", asked["redirect_uri"])


def test_the_operator_can_ask_for_fewer_scopes(service):
    signed_in(service, scopes=["library:read"])
    assert service.authorizations[0]["scope"] == "library:read offline_access"


def test_the_metadata_is_found_without_the_challenge_naming_it(service):
    service.challenge_names_metadata = False
    assert signed_in(service)["SUNO_OAUTH_ISSUER"] == service.issuer


def test_a_client_issued_a_secret_uses_it_at_every_renewal(home, service):
    service.client_secret = "client secret/0001"
    lines = signed_in(service)
    assert lines["SUNO_OAUTH_CLIENT_SECRET"] == "client secret/0001"
    assert lines["SUNO_OAUTH_TOKEN_ENDPOINT_AUTH_METHOD"] == "client_secret_basic"
    provision_from(home, service, lines)
    assert Wake(home).call() == "2500 credits"
    pair = f"client-0001:{quote('client secret/0001', safe='')}".encode()
    expected = f"Basic {base64.b64encode(pair).decode()}"
    assert [form["_authorization"] for form in service.forms] == [expected, expected]


def test_a_client_registered_beforehand_is_used_as_it_is(service):
    service.overrides = {"token_endpoint_auth_methods_supported": ["client_secret_post"]}
    mine = ClientIdentity("mine", Secret("mine-secret-0001"))
    lines = signed_in(service, registered=mine)
    assert service.registrations == []
    assert lines["SUNO_OAUTH_CLIENT_ID"] == "mine"
    assert lines["SUNO_OAUTH_TOKEN_ENDPOINT_AUTH_METHOD"] == "client_secret_post"
    assert service.forms[0]["client_secret"] == "mine-secret-0001"


def test_a_client_registered_beforehand_is_shown_to_no_other_authorization_server(service):
    """The MCP server chooses the authorization server, so it could choose one that collects secrets."""
    mine = ClientIdentity("mine", Secret("mine-secret-0001"))
    with pytest.raises(SignInError, match="registered at https://honest.example"):
        signed_in(service, registered=mine, issuer="https://honest.example")
    assert service.authorizations == [] and service.forms == []
    assert main(["sign-in", "suno", service.url, "--client-id", "mine"]) == 2


@pytest.mark.parametrize("key", ["scopes_supported", "token_endpoint_auth_methods_supported"])
def test_a_list_that_is_not_one_is_read_as_absent(service, key):
    service.overrides = {key: 7}
    assert signed_in(service)["SUNO_OAUTH_REFRESH_TOKEN"]


def test_a_published_client_document_is_used_only_where_the_server_takes_one(service):
    document = "https://client.example/mcp.json"
    assert signed_in(service, metadata_url=document)["SUNO_OAUTH_CLIENT_ID"] == "client-0001"
    service.overrides = {"client_id_metadata_document_supported": True}
    assert signed_in(service, metadata_url=document)["SUNO_OAUTH_CLIENT_ID"] == document
    assert len(service.registrations) == 1


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"deny": "access_denied"}, "not approved: access_denied: The owner said no."),
        ({"iss": "https://other.example"}, "came from another authorization server"),
        (
            {"overrides": {"authorization_response_iss_parameter_supported": True}},
            "did not say which authorization server",
        ),
        ({"overrides": {"code_challenge_methods_supported": None}}, "does not offer PKCE"),
        ({"overrides": {"code_challenge_methods_supported": ["plain"]}}, "does not offer PKCE"),
        ({"overrides": {"registration_endpoint": None}}, "--client-id"),
        ({"resource_overrides": {"resource": "https://o.example"}}, "as another resource"),
        ({"resource_overrides": {"authorization_servers": []}}, "names no authorization server"),
        ({"issues_refresh": False}, "issued no usable refresh token"),
        ({"client_secret": "s-0001", "issued_method": "private_key_jwt"}, "by 'private_key_jwt'"),
        ({"overrides": {"code_challenge_methods_supported": 7}}, "does not offer PKCE"),
        ({"overrides": {"code_challenge_methods_supported": "xS256x"}}, "does not offer PKCE"),
        ({"overrides": {"authorization_endpoint": "https://a\x00b/"}}, "is not a URL"),
        ({"resource_overrides": {"authorization_servers": ["https://a\x00b/"]}}, "is not a URL"),
        ({"resource_overrides": {"authorization_servers": ["https://a/%0a"]}}, "is not"),
        ({"resource_overrides": {"resource": "https://\ud800/mcp"}}, "as another resource"),
        ({"resource_overrides": {"authorization_servers": 7}}, "names no authorization server"),
    ],
)
def test_a_sign_in_that_cannot_be_trusted_or_kept_is_refused(service, changes, reason):
    for name, value in changes.items():
        setattr(service, name, value)
    with pytest.raises(SignInError, match=re.escape(reason)):
        signed_in(service)


def test_an_answer_from_another_server_is_not_even_quoted(service):
    service.deny, service.iss = "access_denied", "https://other.example"
    with pytest.raises(SignInError) as refused:
        signed_in(service)
    assert "access_denied" not in str(refused.value)


def test_the_issuer_the_redirect_names_is_accepted_when_it_is_the_right_one(service):
    service.iss = service.issuer
    service.overrides = {"authorization_response_iss_parameter_supported": True}
    assert signed_in(service)["SUNO_OAUTH_REFRESH_TOKEN"]


def test_a_sign_in_with_no_refresh_token_leaves_nothing_behind_at_the_service(service):
    service.issues_refresh = False
    with pytest.raises(SignInError):
        signed_in(service)
    assert len(service.revoked) == 1


def test_a_redirect_that_is_not_this_sign_ins_neither_finishes_nor_ends_it(service):
    answers = []

    def someone_else_first(page: str) -> None:
        back = parse_qs(urlsplit(page).query)["redirect_uri"][0]
        for query in ("code=theirs&state=guess", "error=access_denied", "code=a&code=b"):
            answers.append(httpx.get(f"{back}?{query}").status_code)
        answers.append(httpx.get(back.replace("/callback", "/")).status_code)
        approve(page)

    lines, _undo = sign_in(
        "suno", service.url, show=lambda text: None, open_page=someone_else_first, approval=10
    )
    assert answers == [400, 400, 400, 404]
    assert dict(lines)["SUNO_OAUTH_REFRESH_TOKEN"]


def test_nobody_approving_ends_the_wait(service):
    with pytest.raises(SignInError, match="nobody approved"):
        sign_in(
            "suno", service.url, show=lambda text: None, open_page=lambda page: None, approval=0.05
        )


def test_a_server_that_does_not_say_how_to_sign_in_is_refused(service):
    with _mcp_oauth.oauth_http(5) as http, pytest.raises(SignInError, match="does not say how"):
        discover(http, f"{service.origin}/nothing")


# --- the command ----------------------------------------------------------------------------------


def _command(*args: str, **options) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "basecradle_harness._mcp_sign_in", *args],
        env=child_env(),
        stderr=subprocess.PIPE,
        text=True,
        **options,
    )


def _page(child: subprocess.Popen) -> str:
    for line in child.stderr:
        if "/authorize?" in line:
            return line.strip()
    raise AssertionError("the command never showed the approval page")


def test_stdout_is_name_value_lines_and_nothing_else(service):
    child = _command("sign-in", "suno", service.url, "--no-browser", stdout=subprocess.PIPE)
    approve(_page(child))
    out, said = child.communicate(timeout=20)
    assert child.returncode == 0, said
    names = [line.partition("=")[0] for line in out.splitlines()]
    assert names == [
        "SUNO_OAUTH_ISSUER",
        "SUNO_OAUTH_RESOURCE",
        "SUNO_OAUTH_CLIENT_ID",
        "SUNO_OAUTH_REFRESH_TOKEN",
    ]
    (grant,) = service.grants.values()
    assert f"SUNO_OAUTH_REFRESH_TOKEN={grant['refresh']}\n" in out
    assert grant["refresh"] not in said and grant["access"] not in out + said


def test_a_sign_in_nobody_could_receive_is_revoked(service):
    reading, writing = os.pipe()
    child = _command("sign-in", "suno", service.url, "--no-browser", stdout=writing)
    os.close(writing)
    os.close(reading)
    approve(_page(child))
    _out, said = child.communicate(timeout=20)
    assert child.returncode == 1
    assert "could not be written to stdout" in said
    assert "has been revoked at the service" in said
    assert service.revoked == ["refresh-token-0002"]


@pytest.mark.parametrize("fault", ["no endpoint", "refuses"])
def test_an_approval_that_could_not_be_revoked_is_said_to_stand(service, fault):
    if fault == "no endpoint":
        service.overrides = {"revocation_endpoint": None}
    else:
        service.revoke_status = 503
    reading, writing = os.pipe()
    child = _command("sign-in", "suno", service.url, "--no-browser", stdout=writing)
    os.close(writing)
    os.close(reading)
    approve(_page(child))
    _out, said = child.communicate(timeout=20)
    assert child.returncode == 1
    assert "could NOT be revoked, so it stands" in said
    assert "Traceback" not in said


def test_an_interrupt_while_revoking_still_says_the_approval_stands(service):
    service.revoke_delay = 1.0
    reading, writing = os.pipe()
    child = _command("sign-in", "suno", service.url, "--no-browser", stdout=writing)
    os.close(writing)
    os.close(reading)
    approve(_page(child))
    deadline = time.monotonic() + 20
    while not service.hits("/auth/revoke") and time.monotonic() < deadline:
        time.sleep(0.01)
    child.send_signal(signal.SIGINT)
    _out, said = child.communicate(timeout=20)
    assert child.returncode == 1
    assert "could NOT be revoked, so it stands" in said


def test_an_interrupt_after_the_code_is_sent_says_the_approval_may_stand(service):
    service.token_delay = 1.0
    child = _command("sign-in", "suno", service.url, "--no-browser", stdout=subprocess.PIPE)
    approve(_page(child))
    deadline = time.monotonic() + 20
    while not service.forms and time.monotonic() < deadline:
        time.sleep(0.01)
    child.send_signal(signal.SIGINT)
    out, said = child.communicate(timeout=20)
    assert (child.returncode, out) == (1, "")
    assert "may already stand at the service" in said


def test_a_terminal_on_stdout_is_refused_before_anything_is_asked(service):
    import pty

    main_end, terminal = pty.openpty()
    child = _command("sign-in", "suno", service.url, stdout=terminal)
    _out, said = child.communicate(timeout=20)
    os.close(terminal)
    os.close(main_end)
    assert child.returncode == 2
    assert "stdout is a terminal" in said
    assert service.requests == []


def test_revoking_ends_the_live_token_and_every_later_wake_says_so(home, service, capsys):
    provision(home, service)
    Wake(home)
    live = state_of(home)
    assert main(["revoke", "suno", "--config-home", str(home)]) == 0
    assert service.revoked == [live["refresh_token"], live["access_token"]]
    assert state_of(home) == {"server": "suno", "revoked": True}
    assert "signed out: its sign-in was revoked" in Wake(home).reason
    assert main(["revoke", "suno", "--config-home", str(home)]) == 0
    assert len(service.revoked) == 2

    provision(home, service)
    assert Wake(home).call() == "2500 credits"


def test_a_revocation_that_failed_keeps_the_token_to_try_again(home, service, capsys):
    provision(home, service)
    Wake(home)
    service.revoke_status = 503
    assert main(["revoke", "suno", "--config-home", str(home)]) == 1
    assert "temporarily_unavailable" in capsys.readouterr().err
    service.revoke_status = 200
    assert main(["revoke", "suno", "--config-home", str(home)]) == 0


def test_a_server_with_no_revocation_endpoint_is_forgotten_and_said_to_stand(home, service, capsys):
    provision(home, service)
    service.overrides = {"revocation_endpoint": None}
    assert main(["revoke", "suno", "--config-home", str(home)]) == 1
    assert "stands at the service" in capsys.readouterr().err
    assert "signed out" in Wake(home).reason


def test_revoking_what_is_not_there_says_so(home, service, capsys):
    write(home, {"url": service.url, "headers": {"Authorization": "Bearer x"}})
    assert main(["revoke", "suno", "--config-home", str(home)]) == 1
    assert "No MCP server named 'suno' signs in with OAuth" in capsys.readouterr().err


def test_a_sign_ins_status_is_read_without_asking_anyone(home, service):
    def read() -> str:
        ((config,), _rejected) = load_mcp_configs_report(home)
        return status(config.oauth)

    write(home, {"url": service.url, "oauth": {}})
    assert read() == "signed_out"
    provision(home, service)
    assert read() == "signed_in"
    main(["revoke", "suno", "--config-home", str(home)])
    asked = len(service.requests)
    assert read() == "revoked"
    assert len(service.requests) == asked


def test_resolved_config_reports_each_sign_in_and_never_a_token(
    home,
    service,
    wake_env,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv("BASECRADLE_CONFIG_HOME", str(home))
    provision(home, service)
    Wake(home)
    report = resolved_config()
    assert report["mcp_oauth"] == {"suno": "signed_in"}
    kept = state_of(home)
    printed = json.dumps(report)
    for token in ("refresh-token-0001", kept["refresh_token"], kept["access_token"]):
        assert token not in printed
