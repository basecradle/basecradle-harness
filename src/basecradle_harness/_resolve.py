"""Deterministic stem → resolved-tool-name resolution, for automation off the box (issue #345).

The question this answers, and nothing else: **given a provider (plus sdk/surface/profile) and a
set of opt-in tool stems, which resolved tool names and built-in wire names activate?**

Why it exists
-------------
A tool's *stem* — its plugin file's name, ``xai_search`` — is not its *resolved name*. One stem can
fan out to several names (``xai_search`` → the ``web_search`` **and** ``x_search`` built-ins;
``code_execution`` → the ``code_interpreter`` built-in **and** the ``code_attach`` tool), and a name
can differ from its stem (``xai_search`` → ``web_search``/``x_search``). The fleet inventory
declares **stems**; a
both-directions ``exact_tools`` pin asserts **names**. Every consumer that has had to bridge those
two has bridged them by *transcribing prose*, and prose has been wrong about it in more than one
repo — the near-miss in basecradle-noc#344 documented ``xai_search`` as resolving to ``x_search``
alone, which as a pin is a permanently-failing converge. **The mapping must be computed, never
transcribed.** This module is where it is computed.

It is the off-box sibling of ``basecradle-harness-wake --resolved-config``, and the split is the
point:

- ``--resolved-config`` answers *what is **this box** doing right now?* — it reads the agent's
  installed ``tools/`` overlay, its ``agent.env``, its ``mcp/`` drop-ins. Ground truth, on the box.
- ``basecradle-harness-resolve`` answers *what **would** this configuration resolve to?* — from the
  **installed package's** shipped defaults alone, with every input an explicit argument. It needs no
  agent, no config home, no credentials and no network, so a GitHub Action computing a pin can run
  it against a pinned harness version and get the same answer the box will.

Determinism is a hard requirement, so three things it deliberately does **not** do:

- it never reads the process environment for a resolution input (every axis is an argument);
- it never consults a config home (the packaged defaults are the whole candidate set);
- it never applies a **runtime** veto (`Tool.load_refusal` — e.g. ``shell`` refusing to run as
  root), because that is a property of the *box*, not of the configuration. Applying it would make
  the answer depend on the euid of whoever ran the command.

The last one is reported in the output's ``omitted`` list rather than left to the reader, alongside
the other honest gap: MCP proxy tools come from an agent's ``mcp/*.json`` drop-ins, which no stem
set can predict.

Everything else routes through the *same* functions a wake uses — `claim_plugins` /
`resolve_plugins` settle activation, `_install`'s AST classifiers decide powerful-vs-benign and
provider affinity, `_merge_memory_tools` folds in the memory provider's tools — so a second,
parallel model of "what wins" cannot exist here to drift.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from basecradle_harness._basecradle import (
    DEFAULT_PROVIDER,
    DEFAULT_SDK,
    KNOWN_PROVIDERS,
    _merge_memory_tools,
    _require_sdk_pairing,
    _surface_for,
    normalize_provider,
)
from basecradle_harness._install import (
    packaged_tool_sources,
    plugin_opts_in,
    plugin_relevant_to,
)
from basecradle_harness._memory_provider import (
    describe_memory_provider,
    memory_provider_named,
)
from basecradle_harness._observability import install_log_handler, last_word
from basecradle_harness._plugins import (
    ActivationContext,
    ResolvedTools,
    ToolPlugin,
    claim_plugins,
    load_default_plugins,
    plugin_env_dependencies,
    resolve_plugins,
)
from basecradle_harness._policy import Policy
from basecradle_harness._tools import Tool
from basecradle_harness._version import __version__

#: The two profiles `--profile` selects, mapped to the policy each one is. Unlike the deploy lever
#: (`_basecradle._profile_from_env`, which **fails closed** on an unrecognized value so a typo in an
#: `agent.env` can never unlock a box), an unrecognized value here is a hard error: this is an
#: explicit argument to a read-only question, and silently answering a *different* question than the
#: one asked is how a wrong pin gets computed.
_PROFILES: dict[str, Policy] = {"locked": Policy.locked(), "unlocked": Policy.unlocked()}

#: The placeholder value stood in for an assumed credential. Never a real secret — a requirement's
#: `credential_vars` are tested for a non-blank value only, so any such string resolves them alike.
_ASSUMED = "<assumed>"

#: The two classes of active tool this command can never derive from a stem set, stated in-band
#: (the output's ``omitted``) rather than left in prose for a caller to remember. Requirement 2 of
#: issue #345 in general form: never silently omit, never silently include — say which assumption
#: was made.
_OMITTED = (
    {
        "source": "mcp",
        "reason": (
            "MCP proxy tools come from an agent's own mcp/*.json drop-ins, which no stem set can "
            "predict. Union them separately (the inventory's mcp_servers axis); "
            "`basecradle-harness-wake --resolved-config` reports the configured servers on the box."
        ),
    },
    {
        "source": "runtime_veto",
        "reason": (
            "A tool's runtime self-veto (Tool.load_refusal — e.g. `shell` refusing to load as "
            "root) is a property of the box, not of this configuration, so it is deliberately not "
            "applied here: the answer must not change with the euid of whoever ran the command. "
            "`--resolved-config` on the box is the authority for that gate."
        ),
    },
)


class UnknownStemError(ValueError):
    """A requested stem names no shipped tool-plugin default — a typo, and always fatal.

    Deliberately **not** the same thing as a stem that is real but inactive here (an xAI tool asked
    for under ``--provider openai``): that is an honest answer this command reports, with a reason.
    A name that exists nowhere in the package is a mistake in the *question*, and answering it
    anyway — by silently contributing nothing — is precisely how a pin ends up short a name and a
    converge fails forever. So it stops, and names the vocabulary.
    """


def _split(names: str | Sequence[str] | None) -> list[str]:
    """Normalize a comma-separated string (or a sequence) of stems into a clean list.

    Accepts the ``--opt-in a,b`` spelling the installer already uses, so an operator's muscle
    memory transfers; a ``.py`` suffix is tolerated for the same reason `_opt_in_scaffold_set`
    tolerates it.
    """
    if names is None:
        return []
    parts = names.split(",") if isinstance(names, str) else list(names)
    return [stem for part in parts if (stem := part.strip().removesuffix(".py"))]


def _plugin_credentials(plugin: ToolPlugin) -> set[str]:
    """The env vars *this* plugin's activation depends on — its resolved names' conditionality.

    Read off each requirement's own `Requirement.credential_vars` rather than a list of known
    credentials, so a plugin added later (``send_direct_message_to_origin`` gating on
    ``NTFY_DM_TOKEN`` was one) is handled with no change here. An `EnvSet` (``OpenAIKey`` is one)
    names its one variable; a gate any one of several keys meets (``openrouter_account_balance``'s
    `OpenRouterKeyHeld`, issue #862) names each, so under ``--assume-credentials`` it is met and
    the names it contributes say which keys they are conditional on.
    """
    return {var for req in plugin.requires for var in req.credential_vars}


def _credential_vars(plugins: Sequence[ToolPlugin]) -> list[str]:
    """Every env var the given plugins' activation requirements read, sorted and deduped."""
    return sorted(set().union(*(_plugin_credentials(p) for p in plugins)) if plugins else set())


def _ungated_vars(plugins: Sequence[ToolPlugin]) -> list[str]:
    """Every env var the given plugins read at call time but never gate on (issue #427).

    The class `_credential_vars` structurally cannot see: a `needs_env` var appears in no
    `requires`, so the activation walk contributes nothing for it and ``credentials.assumed``
    named neither Management Key. Reported beside the gated set rather than folded into it,
    because the two differ in what absence *does* — a gated var absent means the tool is not
    there; an ungated one absent means the tool is there and cannot work.
    """
    return sorted(set().union(*(set(p.needs_env) for p in plugins)) if plugins else set())


def _wanted_vars(plugins: Sequence[ToolPlugin]) -> list[str]:
    """Every env var the given plugins depend on at all — the provisioning answer (issue #427).

    Computed through the shared `plugin_env_dependencies` rather than as the union of the two
    reported splits above, so a *third* way to declare an env dependency added later is picked up
    here by construction instead of quietly falling out of the one field an operator reads.
    """
    return sorted(
        set().union(*(set(plugin_env_dependencies(p)) for p in plugins)) if plugins else set()
    )


def _apply_policy(resolved: ResolvedTools, policy: Policy) -> tuple[ResolvedTools, dict[str, str]]:
    """Drop the tools `policy` forbids, returning the filtered set and ``{name: reason}``.

    The configuration half of `_basecradle._apply_safe_policy`, and only that half: it applies the
    profile's capability gate (what makes ``shell`` visible under ``unlocked`` and refused under
    ``locked``) while deliberately **not** applying `Tool.load_refusal`, the runtime veto — see this
    module's docstring. The reasons it produces are worded identically to the wake's, so a caller
    can match on them across both surfaces.
    """
    permitted: list[Tool] = []
    refused: dict[str, str] = {}
    for tool in resolved.tools:
        if policy.permits(tool):
            permitted.append(tool)
            continue
        blocked = ", ".join(sorted(tool.requires & policy.forbidden))
        refused[tool.name] = f"refused by the safe-by-default policy: needs {blocked}"
    if not refused:
        return resolved, {}
    filtered = replace(
        resolved,
        tools=permitted,
        skipped=resolved.skipped + sorted(refused.items()),
        manifest=[entry for entry in resolved.manifest if entry[0] not in refused],
        # Same prune as the wake's, for the same reason (issue #427): a refused tool takes its
        # env dependency with it, so neither surface reports a credential read by nothing.
        env_dependencies={
            name: deps for name, deps in resolved.env_dependencies.items() if name not in refused
        },
    )
    return filtered, refused


def resolve_stems(
    *,
    provider: str = DEFAULT_PROVIDER,
    sdk: str = DEFAULT_SDK,
    surface: str | None = None,
    model: str = "",
    profile: str = "locked",
    opt_in: str | Sequence[str] | None = None,
    only: str | Sequence[str] | None = None,
    memory_provider: str | None = None,
    assume_credentials: bool = True,
) -> dict[str, object]:
    """Resolve a hypothetical configuration to its active tool names and built-ins.

    Args:
        provider: ``AI_PROVIDER`` — the vendor that bills the account: a known one (``openai`` |
            ``xai`` | ``openrouter`` | ``google`` | ``anthropic`` | ``refuseless``) or any other
            slug, which takes the generic OpenAI-compatible profile (issue #670). A malformed slug
            raises, and so does any `sdk` that cannot reach the vendor (issue #846: a generic
            vendor on a native SDK, a known vendor on another vendor's SDK, an SDK with no
            adapter), exactly as a wake's `_config_from_env` would. The
            generic profile's other precondition, ``AI_BASE_URL``, is a deployment fact this pure
            resolver is never handed, so it is not checked here.
        sdk: ``AI_SDK`` — the vendor SDK package the harness would import.
        surface: ``AI_SDK_SURFACE``. ``None`` resolves to the SDK adapter's own ``DEFAULT_SURFACE``
            (`_surface_for`), so the common case needs no argument; a value not in that adapter's
            declared set raises.
        model: ``AI_MODEL``, for the rare model-scoped requirement. Reported back, not validated.
        profile: ``locked`` (the shipped default) or ``unlocked``. Governs the capability gate:
            under ``locked`` an opted-in ``shell`` is refused and reported with its reason; under
            ``unlocked`` it resolves.
        opt_in: The powerful stems to grant, comma-separated or a sequence — the same vocabulary
            and spelling ``basecradle-harness-install --opt-in`` takes.
        only: Restrict the candidate set to exactly these stems (benign and powerful alike; a
            powerful stem named here is thereby granted). ``None`` means the full shipped default
            set — which is what a fresh install lays down. Use it to model a **pruned** agent,
            whose operator deleted defaults from its overlay.
        memory_provider: ``HARNESS_MEMORY_PROVIDER`` — ``sqlite`` (default), ``mempalace``,
            ``mempalace-previous`` (the same adapter), or a ``module:Class`` path. Its tools are
            part of the resolved set (they are why a pin says ``memory``) but come from no stem,
            so the backend is an input here.
        assume_credentials: When ``True`` (the default), every credential an activation requirement
            reads (``AI_API_KEY``, ``NTFY_DM_TOKEN``, …) is **assumed present**, and the output says
            so — ``credentials.assumed`` names them and every conditional resolved name carries an
            ``assumes_credential`` marker. When ``False`` they are all assumed **absent** and the
            tools that need them report as inactive with their reason. It is one or the other and
            it is always stated: the one thing this must never do is silently include or silently
            omit a credential-gated tool. Assumed is the default because the caller is almost
            always computing a pin for a *provisioned* agent, which by definition holds its key.

            It governs the **gated** credentials only. An **ungated** call-time read
            (`ToolPlugin.needs_env` — issue #427) is not simulated at all, because it decides
            nothing: it is reported under ``credentials.needs_env`` (and per stem) whatever the
            mode, and it is why ``credentials.wanted`` — the union, the answer to *which keys does
            this configuration want provisioned?* — is mode-independent.

    Returns:
        A JSON-serializable report — the field contract documented in the README under
        "A stem is not a tool name".

    Raises:
        ValueError: a malformed provider slug, an unknown SDK or profile, or an SDK-mismatched
            surface.
        UnknownStemError: a requested stem names no shipped tool-plugin default.
    """
    provider = normalize_provider(provider)
    sdk = (sdk or DEFAULT_SDK).strip().lower()
    # The pairing rule a wake's `_config_from_env` reads, so this refuses exactly what every wake
    # refuses (issue #846): a known vendor on another vendor's native SDK, a generic vendor on a
    # native one, and an SDK with no adapter — which matters most here, because a typo'd `--sdk`
    # would otherwise silently answer a *different* question (an `openroute` typo drops
    # `openrouter_search`, and the pin computed from it is short a name).
    _require_sdk_pairing(provider, sdk)
    resolved_surface = _surface_for(sdk, surface, provider)
    profile = (profile or "locked").strip().lower()
    if profile not in _PROFILES:
        raise ValueError(f"Unknown profile {profile!r}; expected one of {tuple(_PROFILES)}.")

    sources = packaged_tool_sources()
    opt_in_stems = _split(opt_in)
    only_stems = _split(only) if only is not None else None
    requested = set(opt_in_stems) | set(only_stems or ())
    if unknown := sorted(requested - set(sources)):
        raise UnknownStemError(
            f"No shipped tool plugin is named: {', '.join(unknown)}. "
            f"The shipped stems are: {', '.join(sorted(sources))}. "
            "(Pass the plugin *file stem*, e.g. 'xai_search', not a tool name it "
            "resolves to, like 'x_search'.)"
        )

    # Per stem, the two source-level classifications the installer makes at scaffold time, applied
    # here to exactly the same files by exactly the same AST readers.
    powerful = {stem: plugin_opts_in(text) for stem, text in sources.items()}
    relevant = {stem: plugin_relevant_to(text, provider) for stem, text in sources.items()}

    # The grant rule, mirroring `_install._opt_in_scaffold_set`: a benign default is laid down for
    # every agent; a powerful one only when named. `only` narrows the benign half on top of that,
    # which is how a deliberately tool-restricted agent is modeled.
    def _granted(stem: str) -> bool:
        if only_stems is not None:
            return stem in requested
        return not powerful[stem] or stem in requested

    candidate_stems = {stem for stem in sources if _granted(stem) and relevant[stem]}

    # Load from the package only — never a config home — and keep just the granted stems. The
    # loader already dropped the provider-mismatched files before importing them.
    loaded = load_default_plugins(provider=provider)
    candidates = [p for p in loaded.plugins if p.stem in candidate_stems]

    # The gated set drives the simulation; the ungated one is reported and gates nothing, so it
    # deliberately never reaches the `ActivationContext` (issue #427). Both are computed
    # mode-independently — what a configuration *wants* does not change with what we pretend is
    # present — and only `assumed` is emptied under `--no-assume-credentials`.
    gated = _credential_vars(candidates)
    ungated = _ungated_vars(candidates)
    credentials = gated if assume_credentials else []
    env: Mapping[str, str] = {var: _ASSUMED for var in credentials}
    ctx = ActivationContext(
        provider=provider, sdk=sdk, surface=resolved_surface, model=model, env=env
    )

    # The same two calls, over the same one ordered pass: `resolve_plugins` for the settled set,
    # `claim_plugins` for the attribution (which plugin won each name).
    resolved = resolve_plugins(candidates, ctx)
    claimed, _ = claim_plugins(candidates, ctx)
    memory = memory_provider_named(memory_provider)
    memory_name, memory_version = describe_memory_provider(memory)
    memory_tools = sorted(tool.name for tool in memory.tools())
    resolved = _merge_memory_tools(resolved, memory)
    resolved, refused = _apply_policy(resolved, _PROFILES[profile])
    memory.close()  # a no-op on the built-ins (the store connection is opened lazily, never here)

    # A shipped default that failed to import contributes no names. The wake degrades the same way
    # (so a pin computed from this still matches that box) — but it must not be *invisible*, or the
    # report reads as an ordinary absence. `_classify_broken` already logged it at ERROR; this puts
    # it in the machine-readable answer too.
    broken = [
        {"stem": name.removesuffix(".py"), "file": name, "error": error}
        for name, error in sorted(loaded.broken_defaults)
    ]
    stems, skipped, excluded = _attribute(
        sources=sources,
        powerful=powerful,
        relevant=relevant,
        granted=_granted,
        candidates=candidates,
        claimed=claimed,
        refused=refused,
        broken=broken,
        # The settled active **names** — the same `manifest` authority `ResolvedTools.__post_init__`
        # filters its own `skipped` against, read off the resolution this report describes rather
        # than recomputed here, so the two surfaces cannot disagree about what "active" means.
        active=frozenset(name for name, _note in resolved.manifest),
        ctx=ctx,
    )
    return {
        "harness_version": __version__,
        "ai_provider": provider,
        "ai_sdk": sdk,
        "ai_sdk_surface": resolved_surface,
        "ai_model": model,
        "active_profile": profile,
        "credentials": {
            "mode": "assumed" if assume_credentials else "absent",
            "assumed": credentials,
            "needs_env": ungated,
            "wanted": _wanted_vars(candidates),
        },
        "memory": {
            "provider": memory_name,
            "provider_version": memory_version,
            "tools": memory_tools,
        },
        "requested_stems": sorted(requested),
        "tools": sorted(tool.name for tool in resolved.tools),
        "builtins": sorted(resolved.builtins),
        "opt_in_tools": list(resolved.opt_in_stems),
        "stems": stems,
        "skipped": skipped,
        "excluded_stems": excluded,
        "broken": broken,
        "omitted": [dict(entry) for entry in _OMITTED],
    }


@dataclass
class _StemReport:
    """One stem's accumulating verdict, materialized into its JSON entry by `as_json`."""

    opt_in: bool
    granted: bool
    excluded: str | None = None
    broken: str | None = None
    tools: list[str] = field(default_factory=list)
    builtins: list[str] = field(default_factory=list)
    credentials: set[str] = field(default_factory=set)
    #: The stem's ungated call-time env reads (`ToolPlugin.needs_env`, issue #427). Unlike
    #: `credentials` it is **not** conditional on the plugin having claimed a name: an
    #: `assumes_credential` describes a name that activated *because* we assumed a var present,
    #: while this is a property of the plugin file itself and true whatever the plugin resolved to.
    needs_env: set[str] = field(default_factory=set)
    skipped: list[dict[str, str]] = field(default_factory=list)

    def as_json(self) -> dict[str, object]:
        """The stable per-stem shape: status + reason + the names it did and did not contribute."""
        active = bool(self.tools or self.builtins)
        if self.excluded is not None:
            status, reason = "excluded", self.excluded
        elif self.broken is not None:
            # A shipped default that will not import contributes nothing — and would otherwise
            # read as an ordinary "inactive", which is a lie: the config did not exclude it, the
            # package is defective. Left unsaid it is a **silently short pin**, the precise
            # failure this command exists to foreclose, so it gets its own status and rides the
            # report's top-level `broken` list too.
            status, reason = "broken", f"shipped default failed to load: {self.broken}"
        elif active:
            status, reason = "active", None
            # A stem can be active *and* have skips (`code_execution` under xAI activates its
            # built-in while `code_attach` self-excludes), so the skips ride the entry either way.
        else:
            reasons = dict.fromkeys(item["reason"] for item in self.skipped)
            status = "inactive"
            reason = "; ".join(reasons) or "no plugin activated"
        return {
            "opt_in": self.opt_in,
            "granted": self.granted,
            "status": status,
            "reason": reason,
            "tools": sorted(self.tools),
            "builtins": sorted(self.builtins),
            "assumes_credential": sorted(self.credentials),
            "needs_env": sorted(self.needs_env),
            "skipped": self.skipped,
        }


def _attribute(
    *,
    sources: Mapping[str, str],
    powerful: Mapping[str, bool],
    relevant: Mapping[str, bool],
    granted: Callable[[str], bool],
    candidates: Sequence[ToolPlugin],
    claimed: Mapping[str, ToolPlugin],
    refused: Mapping[str, str],
    broken: Sequence[Mapping[str, str]],
    active: frozenset[str],
    ctx: ActivationContext,
) -> tuple[dict[str, dict[str, object]], list[dict[str, str]], list[dict[str, str]]]:
    """Attribute every resolved (and every unresolved) name back to the stem that produced it.

    Returns ``(stems, skipped, excluded_stems)``:

    - **stems** — *every* shipped stem, so one call is a complete map and a caller computing the
      delta of adding a stem never needs a second invocation. Each entry carries its status, the
      names it contributed, the reasons it did not, and which credentials its names are
      conditional on.
    - **skipped** — the flat, name-level "why isn't this tool here?" trail, each entry attributed
      to its stem. The counterpart of ``--resolved-config``'s ``skipped``, with the attribution
      that surface has no way to carry — and being its counterpart it holds the same invariant
      (issue #497): **a name in `active` is never in it**, so a variant shadowed by another plugin
      claiming the same model-facing name (``code_execution``'s two provider variants) does not
      read as a capability the config failed to get. The *per-stem* ``skipped`` is unfiltered by
      design: it is that stem's own trail, and an active stem carrying skips is the shape
      `_StemReport.as_json` already documents.
    - **excluded_stems** — the stem-level exclusions decided *before* activation ran: not granted,
      or not relevant to this provider. A *name* is skipped; a *stem* is excluded — different
      things, so they are different lists.

    `broken` (the shipped defaults that would not import) is threaded in so those stems report as
    ``broken`` rather than as an ordinary ``inactive``, which would misattribute a package defect
    to the configuration.

    The walk is over the candidate plugins themselves and reads its verdicts out of `claimed` (the
    map `claim_plugins` produced), so it can only ever agree with the resolution it describes.
    """
    failed = {entry["stem"]: entry["error"] for entry in broken}
    reports: dict[str, _StemReport] = {}
    excluded: list[dict[str, str]] = []
    for stem in sorted(sources):
        is_granted = granted(stem)
        if not is_granted:
            why = (
                "powerful (opt-in) tool not granted; pass --opt-in to grant it"
                if powerful[stem]
                else "not in --only"
            )
        elif not relevant[stem]:
            why = f"not relevant to the {ctx.provider!r} provider"
        else:
            why = None
        reports[stem] = _StemReport(
            opt_in=powerful[stem],
            granted=is_granted,
            excluded=why,
            broken=failed.get(stem),
        )
        if why is not None:
            excluded.append({"stem": stem, "reason": why})

    skipped: list[dict[str, str]] = []
    for plugin in candidates:
        # Every candidate came from a granted, shipped stem, so its report always exists.
        stem = str(plugin.stem)
        report = reports[stem]
        name = plugin.resolved_name
        # Recorded here rather than on the contributing branch below, deliberately: an ungated
        # read is a fact about the plugin, not about whether it won a name, so an *inactive*
        # stem still names the key it would need (issue #427).
        report.needs_env |= set(plugin.needs_env)
        if not plugin.active(ctx):
            reason = plugin.unmet(ctx)
        elif claimed.get(name) is not plugin:
            # Two active plugins claimed one name; the later one won (overlay precedence). Rare
            # among the shipped defaults — but reported rather than vanished, because a name that
            # silently belongs to a different stem is the whole failure class this command closes.
            reason = f"overridden by a later plugin claiming {name!r}"
        elif name in refused:
            reason = refused[name]
        else:
            # A built-in contributes its **wire** name, which is not always its model-facing name
            # (`code_execution` is served by the `code_interpreter` built-in on OpenAI). The wire
            # name is what `--resolved-config` reports under `builtins`, so it is what a pin holds.
            if plugin.is_builtin:
                assert plugin.builtin is not None  # guaranteed by ToolPlugin.__post_init__
                report.builtins.append(plugin.builtin)
            else:
                report.tools.append(name)
            report.credentials |= _plugin_credentials(plugin)
            continue
        report.skipped.append({"name": name, "reason": reason})
        if name not in active:  # a name the config *got* is not a "why isn't this tool here?"
            skipped.append({"name": name, "stem": stem, "reason": reason})

    skipped.sort(key=lambda item: (item["name"], item["stem"]))
    return {stem: report.as_json() for stem, report in reports.items()}, skipped, excluded


def main(argv: list[str] | None = None) -> int:
    """The ``basecradle-harness-resolve`` entrypoint: print the resolution as JSON, then exit.

    Exit 0 on success; 1 on a bad question (a malformed provider, an unknown profile, an SDK-mismatched surface,
    an unknown stem, an unloadable memory provider) with the reason on stderr and **no JSON on
    stdout** — a half-answer an automation might parse is worse than none, and a stem typo
    producing a short pin is the exact failure this command exists to prevent.
    """
    install_log_handler()  # a WARNING is one line, whatever its text holds (issue #912)
    parser = argparse.ArgumentParser(
        prog="basecradle-harness-resolve",
        description=(
            "Resolve a hypothetical agent configuration to the tool names and server-side "
            "built-ins it activates, as JSON. Pure: no config home, no credentials, no network, "
            "no writes — every input is an argument, so the same arguments always give the same "
            "answer. For what a live box is actually running, use "
            "`basecradle-harness-wake --resolved-config`."
        ),
    )
    parser.add_argument(
        "--provider",
        default=DEFAULT_PROVIDER,
        help=(
            f"AI_PROVIDER — the vendor that bills the account: a known one "
            f"({', '.join(KNOWN_PROVIDERS)}) or any other slug, which takes the generic "
            f"OpenAI-compatible profile (default: {DEFAULT_PROVIDER})."
        ),
    )
    parser.add_argument(
        "--sdk",
        default=DEFAULT_SDK,
        help=f"AI_SDK — the vendor SDK package the harness would import (default: {DEFAULT_SDK}).",
    )
    parser.add_argument(
        "--surface",
        default=None,
        help=(
            "AI_SDK_SURFACE — validated against the SDK adapter's declared surfaces "
            "(default: that adapter's own DEFAULT_SURFACE)."
        ),
    )
    parser.add_argument("--model", default="", help="AI_MODEL, for a model-scoped requirement.")
    parser.add_argument(
        "--profile",
        default="locked",
        choices=sorted(_PROFILES),
        help="HARNESS_PROFILE — the policy profile gating shell-class tools (default: locked).",
    )
    parser.add_argument(
        "--opt-in",
        default="",
        metavar="NAMES",
        help=(
            "comma-separated powerful plugin file stems to grant — the same vocabulary "
            "`basecradle-harness-install --opt-in` takes, e.g. --opt-in xai_search."
        ),
    )
    parser.add_argument(
        "--only",
        default=None,
        metavar="NAMES",
        help=(
            "restrict the candidate set to exactly these stems (a powerful stem named here is "
            "thereby granted) — how you model an agent whose overlay was pruned. Omitted: the "
            "full shipped default set, which is what a fresh install lays down."
        ),
    )
    parser.add_argument(
        "--memory-provider",
        default=None,
        metavar="NAME",
        help=(
            "HARNESS_MEMORY_PROVIDER — sqlite (default), mempalace, mempalace-previous (the same "
            "adapter), or a module:Class path. Its tools are part of the resolved set but come "
            "from no stem, so it is an input here."
        ),
    )
    credentials = parser.add_mutually_exclusive_group()
    credentials.add_argument(
        "--assume-credentials",
        dest="assume_credentials",
        action="store_true",
        default=True,
        help=(
            "assume every credential an activation requirement reads is present (the default); "
            "the report names them and marks each conditional tool with assumes_credential."
        ),
    )
    credentials.add_argument(
        "--no-assume-credentials",
        dest="assume_credentials",
        action="store_false",
        help="assume every such credential is absent; the tools needing one report as inactive.",
    )
    args = parser.parse_args(argv)

    try:
        report = resolve_stems(
            provider=args.provider,
            sdk=args.sdk,
            surface=args.surface,
            model=args.model,
            profile=args.profile,
            opt_in=args.opt_in,
            only=args.only,
            memory_provider=args.memory_provider,
            assume_credentials=args.assume_credentials,
        )
    except (ValueError, TypeError, ImportError) as error:
        # The classes a *bad question* raises — a malformed provider, an unknown profile/surface/stem
        # (`ValueError`, which `UnknownStemError` extends), and a `--memory-provider` path that
        # does not import or is not a `MemoryProvider` (`ImportError`/`TypeError`). Anything else
        # is a defect in the package, and it propagates as a traceback rather than being dressed
        # up as the caller's mistake.
        print(f"basecradle-harness-resolve: {last_word(error)}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0
