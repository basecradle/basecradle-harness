"""No representation of a credential-holding harness object emits the credential (issue #599).

The class (basecradle#612): *a generic serializer or representation of an object holding a
credential emits the credential.* Every object in this package that holds one is built here with a
fabricated, distinct fake, driven through every surface the sweep measured, and the output grepped
for every fake. A surface may refuse (raise); it may never emit. `json.dump` to a stream is checked
for what it *wrote before raising*, because a circular-reference error arrives after the bytes.

Each holder is also checked the other way round: the credential still reaches the one call that
needs it, revealed — a redaction that also stopped the key leaving would be a broken agent.
"""

from __future__ import annotations

import copy
import dataclasses
import gc
import importlib
import importlib.resources
import io
import json
import logging
import pickle
import pprint
import subprocess
from pathlib import Path

import httpx
import pytest
import respx

from basecradle_harness import _secret
from basecradle_harness._anthropic import AnthropicProvider
from basecradle_harness._audio import Transcriber
from basecradle_harness._direct_message import DirectMessageTool
from basecradle_harness._grok import GrokGenerateImageTool
from basecradle_harness._images import GenerateImageTool
from basecradle_harness._mcp import (
    HttpMcpClient,
    McpServerConfig,
    StdioMcpClient,
    revealed,
)
from basecradle_harness._mcp_oauth import McpOAuth, SignIn, parse_oauth
from basecradle_harness._openrouter_account import OpenRouterAccountBalanceTool
from basecradle_harness._platform import PlatformContext
from basecradle_harness._refuseless_account import RefuselessAccountBalanceTool
from basecradle_harness._rerank import MemPalaceReranker
from basecradle_harness._secret import (
    HELD_VALUE_FLOOR,
    Secret,
    configured_values,
    known_secrets,
    names_a_credential,
    reveal,
    secret,
    without_held_values,
)
from basecradle_harness._token import SelfHealingBaseCradle
from basecradle_harness._xai_account import XaiAccountBalanceTool
from basecradle_harness._xai_sdk import XaiSdkProvider
from tests.test_token import NEW_TOKEN, minted, unauthorized
from tests.test_wake import BC_URL, TIMELINE_UUID, build_wake, platform  # noqa: F401 - fixture

# One fake per credential kind, each distinct, so a hit names which one leaked.
PLATFORM = "bc_uat_KqI8zFxkQ0OZ8vYwT7mWcVtR3nSdLpEa"
PASSWORD = "pw-Zx9-correct-horse-battery-staple"
OPENAI = "sk-proj-FAKEfakeFAKEfake0123456789abcdef"
XAI = "xai-FAKEfakeFAKEfake0123456789abcdefFAKE"
ANTHROPIC = "sk-ant-api03-FAKEfakeFAKEfake0123456789abcdef-AA"
OPENROUTER = "sk-or-v1-fakefakefakefake0123456789abcdef0123"
MANAGEMENT = "mgmt-FAKEfakeFAKEfake0123456789"
REFUSELESS = "sk-rl-FAKEfakeFAKEfake0123456789abcd"
NTFY = "tk_fakefakefakefake0123456789"
MCP_ENV = "ghp_FAKEfakeFAKEfake0123456789abcdef"
MCP_HEADER = "Bearer mcp-FAKEfakeFAKE0123456789"
MCP_REFRESH = "mcp-refresh-FAKEfakeFAKE0123456789"
MCP_CLIENT = "mcp-client-FAKEfakeFAKE0123456789"
FAKES = (
    PLATFORM,
    PASSWORD,
    OPENAI,
    XAI,
    ANTHROPIC,
    OPENROUTER,
    MANAGEMENT,
    REFUSELESS,
    NTFY,
    MCP_ENV,
    MCP_HEADER,
    MCP_REFRESH,
    MCP_CLIENT,
)


def _leaked(text: str) -> list[str]:
    return [fake for fake in FAKES if fake in text]


def _stream(obj: object) -> str:
    """What ``json.dump(obj, fp, default=vars)`` wrote — including before it raised."""
    fp = io.StringIO()
    try:
        json.dump(obj, fp, default=vars)
    except (TypeError, ValueError):
        pass
    return fp.getvalue()


def _logged(fmt: str, obj: object) -> str:
    stream = io.StringIO()
    logger = logging.getLogger("tests.test_secret")
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        logger.debug(fmt, obj)
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


#: Every surface the sweep measured. Each returns the text it produced; one that raises refused.
SURFACES = {
    "repr": repr,
    "str": str,
    "format": lambda o: f"{o}",
    "pprint": pprint.pformat,
    "vars": lambda o: repr(vars(o)),
    # What Sentry, rich and cgitb render: every local's attributes, one level deep.
    "vars one level": lambda o: "\n".join(f"{k}={v!r}" for k, v in vars(o).items()),
    "json.dumps(default=vars)": lambda o: json.dumps(o, default=vars),
    "json.dump(fp, default=vars)": _stream,
    "json.dumps(vars, default=str)": lambda o: json.dumps(vars(o), default=str),
    "asdict": lambda o: repr(dataclasses.asdict(o)) if dataclasses.is_dataclass(o) else "",
    "pickle": lambda o: repr(pickle.dumps(o)),
    "__reduce_ex__": lambda o: repr(o.__reduce_ex__(2)),
    "copy": lambda o: repr(vars(copy.copy(o))),
    "deepcopy": lambda o: repr(vars(copy.deepcopy(o))),
    "logging %r": lambda o: _logged("%r", o),
    "logging %s": lambda o: _logged("%s", o),
}


def _assert_emits_nothing(obj: object) -> None:
    for name, surface in SURFACES.items():
        try:
            text = surface(obj)
        except Exception:  # noqa: BLE001 - refusing is an acceptable answer; emitting is not
            text = ""
        assert not _leaked(text), f"{type(obj).__name__} emits {_leaked(text)} through {name}"


def _mcp_config(**overrides) -> McpServerConfig:
    fields = {
        "name": "github",
        "command": "npx",
        "env": {"GITHUB_TOKEN": MCP_ENV},
        "headers": {"Authorization": MCP_HEADER},
    }
    return McpServerConfig(**{**fields, **overrides})


def _mcp_sign_in() -> McpOAuth:
    """A hosted server's OAuth sign-in (issue #1123), with both of its credentials."""
    return parse_oauth(
        {
            "issuer": "https://auth.example",
            "resource": "https://h/mcp",
            "client_id": "client-0001",
            "refresh_token": MCP_REFRESH,
            "client_secret": MCP_CLIENT,
        },
        server="suno",
        url="https://h/mcp",
        state=Path("/nonexistent/mcp-oauth/suno.json"),
    )


def _self_healing() -> SelfHealingBaseCradle:
    return SelfHealingBaseCradle(PLATFORM, email="nova@example.com", password=PASSWORD)


# --- the type itself -------------------------------------------------------------------------


def test_a_secret_shows_nothing_and_reveals_on_request():
    key = Secret(OPENAI)
    assert repr(key) == str(key) == f"{key}" == "Secret('[REDACTED]')"
    assert key.reveal() == OPENAI
    assert key == Secret(OPENAI) and key != Secret(XAI)
    assert bool(key) and not Secret("")


def test_a_secret_has_no_dict_to_expand():
    with pytest.raises(TypeError):
        vars(Secret(OPENAI))


def test_a_secret_refuses_pickle_naming_the_risk():
    with pytest.raises(TypeError, match="holds a credential"):
        pickle.dumps(Secret(OPENAI))
    with pytest.raises(TypeError, match="holds a credential"):
        Secret(OPENAI).__reduce_ex__(2)


def test_a_copy_is_the_same_secret_never_a_second_one():
    key = Secret(OPENAI)
    assert copy.copy(key) is key
    assert copy.deepcopy({"k": key})["k"] is key


def test_the_optional_helpers_keep_none_meaning_read_the_environment():
    assert secret(None) is None and secret("") is None
    assert reveal(None) is None
    assert reveal(secret(OPENAI)) == OPENAI


# --- every holder, every surface --------------------------------------------------------------


HOLDERS = {
    "SelfHealingBaseCradle": _self_healing,
    "PlatformContext": lambda: PlatformContext(client=_self_healing(), timeline=TIMELINE_UUID),
    "XaiSdkProvider": lambda: XaiSdkProvider("grok-4.3", api_key=XAI),
    "AnthropicProvider": lambda: AnthropicProvider("claude-haiku-5-5", api_key=ANTHROPIC),
    "MemPalaceReranker": lambda: MemPalaceReranker(model="m", api_key=OPENROUTER, providers=["x"]),
    "GenerateImageTool": lambda: GenerateImageTool(api_key=OPENAI),
    "GrokGenerateImageTool": lambda: GrokGenerateImageTool(api_key=XAI),
    "Transcriber": lambda: Transcriber(api_key=OPENAI),
    "XaiAccountBalanceTool": lambda: XaiAccountBalanceTool(management_key=MANAGEMENT),
    "OpenRouterAccountBalanceTool": lambda: OpenRouterAccountBalanceTool(management_key=MANAGEMENT),
    "OpenRouterAccountBalanceTool(api_key)": lambda: OpenRouterAccountBalanceTool(
        api_key=OPENROUTER
    ),
    "RefuselessAccountBalanceTool": lambda: RefuselessAccountBalanceTool(api_key=REFUSELESS),
    "DirectMessageTool": lambda: DirectMessageTool(token=NTFY),
    "McpServerConfig": _mcp_config,
    "StdioMcpClient": lambda: StdioMcpClient(_mcp_config(), 5.0),
    "HttpMcpClient": lambda: HttpMcpClient(_mcp_config(command=None, url="https://h/mcp"), 5.0),
    "McpOAuth": _mcp_sign_in,
    "ClientIdentity": lambda: _mcp_sign_in().client,
    "SignIn": lambda: SignIn(_mcp_sign_in(), 5.0),
    "HttpMcpClient(oauth)": lambda: HttpMcpClient(
        _mcp_config(command=None, url="https://h/mcp", headers={}, oauth=_mcp_sign_in()), 5.0
    ),
}


@pytest.mark.parametrize("build", HOLDERS.values(), ids=HOLDERS.keys())
def test_no_representation_of_a_holder_emits_its_credential(build):
    _assert_emits_nothing(build())


def test_the_platform_client_floor_carries_the_sdk_fix():
    """`basecradle>=0.13.0` is this repo's half of basecradle-python#242 — pinned, so a floor that
    slips back to a release whose client kept its token in ``__dict__`` fails here."""
    _assert_emits_nothing(SelfHealingBaseCradle(PLATFORM))


def test_an_mcp_config_still_shows_which_variables_it_sets():
    shown = repr(_mcp_config())
    assert "GITHUB_TOKEN" in shown and "Authorization" in shown
    assert "Secret('[REDACTED]')" in shown


# --- …and the credential still reaches the call that needs it -------------------------------


def test_a_remint_sends_the_real_password(tmp_path):
    with respx.mock(base_url=BC_URL) as router:
        router.get("/ping").mock(side_effect=[unauthorized(), httpx.Response(200, json={})])
        login = router.post("/session").mock(return_value=minted())
        client = _self_healing()
        try:
            client.request("GET", "/ping")
        finally:
            client.close()
    assert PASSWORD in login.calls.last.request.content.decode()
    assert client.token == NEW_TOKEN


def test_a_rebuilt_xai_client_gets_the_key_itself(monkeypatch):
    provider = XaiSdkProvider("grok-4.3", api_key=XAI)
    built: list[dict] = []
    monkeypatch.setattr(provider._xai, "Client", lambda **kwargs: built.append(kwargs) or object())
    provider.bind_conversation("timeline:019e7750-66ee-7f53-829f-13a8a710b6da")
    provider._bound_client()
    assert built and built[-1]["api_key"] == XAI


def test_an_http_mcp_client_sends_the_header_itself():
    client = HttpMcpClient(_mcp_config(command=None, url="https://h/mcp"), 5.0)
    assert client._client.headers["Authorization"] == MCP_HEADER
    assert revealed(_mcp_config().headers) == {"Authorization": MCP_HEADER}


def test_a_stdio_mcp_server_is_started_with_the_env_value_itself(monkeypatch):
    seen: dict = {}

    def popen(*args, **kwargs):
        seen.update(kwargs)
        raise OSError("not started in this test")

    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(Exception):  # noqa: B017 - the start failing is the point; we read its env
        StdioMcpClient(_mcp_config(), 5.0).start()
    assert seen["env"]["GITHUB_TOKEN"] == MCP_ENV


@pytest.mark.parametrize(
    ("build", "attribute", "value"),
    [
        (lambda: GenerateImageTool(api_key=OPENAI), "_key", OPENAI),
        (lambda: GrokGenerateImageTool(api_key=XAI), "_key", XAI),
        (lambda: Transcriber(api_key=OPENAI), "key", OPENAI),
    ],
    ids=["GenerateImageTool", "GrokGenerateImageTool", "Transcriber"],
)
def test_a_tool_still_hands_its_explicit_key_on(build, attribute, value):
    found = getattr(build(), attribute)
    assert (found() if callable(found) else found) == value


# --- a held value in a vendor's error text (issue #1077) -------------------------------------------


@pytest.mark.parametrize(
    ("name", "names_one"),
    [
        ("AI_API_KEY", True),
        ("BASECRADLE_TOKEN", True),
        ("BASECRADLE_PASSWORD", True),
        ("WEBHOOK_SIGNING_SECRET", True),
        ("GPG_PASSPHRASE", True),
        ("SECRET_KEY_BASE", True),
        ("EMAIL_PASS", True),
        ("EMAIL_PASS_BASE", True),
        ("X-Mail-Pass", True),
        ("PASSENGER", False),
        ("PASS_COUNT", False),
        ("X-API-Key", True),
        ("AI_MODEL", False),
        ("KEYBOARD", False),
        ("TOKEN_LIMIT", False),
    ],
)
def test_a_name_names_a_credential_by_its_last_word(name, names_one):
    assert names_a_credential(name) is names_one


def test_a_held_value_is_replaced_exactly_and_nothing_else_is_read(monkeypatch):
    """By value, longest first, stripped, every occurrence; a made-up credential-shaped line the
    process does not hold is left as written."""
    long = "Pz4Wq8Lm2Xv7Tn9Rb5Kc3Hd6Jf1Gs0Ya"
    monkeypatch.setenv("FAL_KEY", f"{long}\n")  # an env file's trailing newline
    monkeypatch.setenv("OTHER_TOKEN", long[:HELD_VALUE_FLOOR])  # a prefix of the first
    monkeypatch.setenv("AI_MODEL", "not-a-credential-by-its-name")
    text = f"{long} {long}. EXAMPLE_TOKEN=not-a-real-value-12345 not-a-credential-by-its-name"
    assert without_held_values(text) == (
        "[redacted] [redacted]. EXAMPLE_TOKEN=not-a-real-value-12345 not-a-credential-by-its-name"
    )


def test_a_held_secret_object_is_replaced_whatever_the_environment_holds():
    held = secret("fabricated-value-only-a-Secret-holds-01")
    assert without_held_values(f"key {reveal(held)} refused") == "key [redacted] refused"


def test_a_value_wrapped_only_for_privacy_is_left():
    """An MCP server's ``env`` entry whose name names no credential is wrapped to keep it out of a
    representation, and is not a credential to replace (a browsers path)."""
    path = "/home/nova/.cache/ms-playwright/chromium"
    config = McpServerConfig(name="pw", command="npx", env={"BROWSERS_PATH": path})
    assert revealed(config.env) == {"BROWSERS_PATH": path}
    assert path not in known_secrets()
    assert without_held_values(f"launching {path}") == f"launching {path}"


def test_a_held_secret_is_known_while_it_lives_and_forgotten_after():
    value = "fabricated-value-only-a-Secret-holds-02"
    held = Secret(value)
    assert value in known_secrets()
    assert value not in repr(vars(_secret))  # held weakly, as objects: a walk finds no value
    del held
    gc.collect()
    assert value not in known_secrets()
    assert without_held_values(f"key {value}") == f"key {value}"


def test_a_value_under_the_floor_is_left(monkeypatch):
    """A short value is an ordinary word as often as a credential."""
    monkeypatch.setenv("DB_PASSWORD", "x" * (HELD_VALUE_FLOOR - 1))
    assert without_held_values("x" * (HELD_VALUE_FLOOR - 1)) == "x" * (HELD_VALUE_FLOOR - 1)


def test_the_held_values_are_read_on_every_call_never_cached(monkeypatch):
    monkeypatch.setenv("FAL_KEY", "first-fabricated-value-0001")
    assert "first-fabricated-value-0001" in configured_values()
    monkeypatch.setenv("FAL_KEY", "second-fabricated-value-0002")
    assert "second-fabricated-value-0002" in configured_values()
    assert "first-fabricated-value-0001" not in configured_values()


def test_the_interior_redaction_is_gone():
    """The module cannot be imported and the package carries no file of secret shapes."""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("basecradle_harness._redaction")
    package = importlib.resources.files("basecradle_harness")
    assert {entry.name for entry in (package / "data").iterdir() if entry.is_file()} == {
        "prices.json"
    }
