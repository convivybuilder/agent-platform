"""Which gateway providers an install has enabled (CQ·667, slice 1 of E34).

E34's security review (2026-10-23, platform/decisions): a fresh
install must call no model provider beyond Anthropic and OpenAI until the
operator turns one on by name, with the command `sbin/model-provider`
(installed to `/opt/builder/libexec/model-provider`, root-owned) writes. This
module is the READ side: it maps a resolved gateway model to the provider
that serves it, and answers whether that provider is enabled.

This slice builds the record format and the resolver ONLY. Nothing calls
`refusal()` yet — bin/agentctl and co wire it in in a later slice of E34.

THE MAP KEYS ON THE EXACT RESOLVED ID, NEVER A PROVIDER-STRING PREFIX. `mimo`
(Xiaomi's MiMo-V2.5-Pro) is served behind an `openai/` prefix
(gateway/config.yaml, litellm's OpenAI-compatible path is the only one with a
transformation module for it) precisely because it is NOT OpenAI — deriving
its provider by stripping that prefix would wrongly read it as OpenAI, always
enabled, and never gated. Keying MODEL_PROVIDERS on the exact gateway group
name sidesteps that: `mimo` and `gpt5` are two unrelated keys, regardless of
what either one's underlying provider string looks like.

A resolved id absent from MODEL_PROVIDERS is passed through, not refused: an
Anthropic or Codex model never appears in this map at all, so refusal()
returns None for either without this module needing to recognize either
model family by name. The one invariant this relies on is that MODEL_PROVIDERS
covers every gateway group bin/agentctl's GATEWAY_MODEL_GROUPS can produce —
tests/test_model_providers.py pins that against the real table, so a new
gateway group lands here mapped before anything can resolve to it unmapped.
"""
from __future__ import annotations

from pathlib import Path

# The install's model-provider record (brief: "one tab-separated line per
# provider: provider, operator, UTC time"), root-owned, mode 0644, written
# only by sbin/model-provider under sudo. A FIXED PATH, never an environment
# override — a session cannot point a model-provider check at a record it
# wrote itself. Read fresh on every call (never cached), the same contract
# crew_registration._install_entities documents for the same reason. Private,
# so a caller that needs a seam for a test passes `record_path=` to
# `read_enabled_providers`/`refusal` instead of reaching in to monkeypatch
# this constant.
_RECORD_PATH = Path("/opt/builder/config/model-providers")

# Resolved gateway group name -> provider name. Keep in sync with
# bin/agentctl's GATEWAY_MODEL_GROUPS (every value there needs an entry here)
# and gateway/config.yaml's model_name list — tests/test_model_providers.py
# checks the first of those against the real table.
MODEL_PROVIDERS = {
    "gpt5": "openai",
    "deepseek": "deepseek",
    "deepseek-pro": "deepseek",
    "kimi": "moonshot",
    "kimi-code": "moonshot",
    "mimo": "xiaomi",
    "glm": "zai",
}

# Always enabled, carries no record line — "gpt5 belongs to openai, which is
# always enabled and needs no line" (brief). Anthropic's own models never
# appear in MODEL_PROVIDERS at all, so they need no entry here either.
BUILTIN_PROVIDERS = frozenset({"openai"})

# The providers sbin/model-provider's `enable`/`disable` govern — every
# MODEL_PROVIDERS value that isn't always-on.
KNOWN_PROVIDERS = frozenset(MODEL_PROVIDERS.values()) - BUILTIN_PROVIDERS


class RecordError(Exception):
    """The provider record exists but is not readable as one tab-separated
    provider/operator/time line per row."""


def read_enabled_providers(*, record_path: "Path | None" = None) -> "frozenset[str]":
    """The providers this install has enabled, read fresh from `record_path`
    (default `_RECORD_PATH`). An absent file means no provider has ever been
    enabled — built-in providers only. Raises `RecordError`, naming the path
    and the line, when a non-empty line is not exactly three tab-separated,
    non-empty fields (provider, operator, UTC time)."""
    path = _RECORD_PATH if record_path is None else record_path
    try:
        text = path.read_text()
    except FileNotFoundError:
        return frozenset()
    except OSError as exc:
        raise RecordError(f"{path}: {exc}") from exc

    providers = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line:
            continue
        fields = line.split("\t")
        if len(fields) != 3 or not all(fields):
            raise RecordError(
                f"{path}:{line_no}: expected provider<TAB>operator<TAB>time, got {line!r}")
        providers.append(fields[0])
    return frozenset(providers)


def refusal_for_provider(provider: str, resolved_model: str, *,
                          record_path: "Path | None" = None) -> "str | None":
    """None when `provider` may serve `resolved_model`; otherwise the refusal
    message naming `resolved_model`, `provider` and the enable command.

    This is the PROVIDER-keyed half of the gate: for a caller that already
    knows the provider by some route other than `MODEL_PROVIDERS` (CQ·668
    round 2 — bin/agentctl's `_provider_refusal_for` resolves a gateway
    literal with no exact `GATEWAY_MODEL_GROUPS` entry by its own prefix,
    since `MODEL_PROVIDERS` is keyed on group names and would otherwise miss
    it). `refusal()` below is the group-keyed wrapper every mapped literal
    uses; this is what it calls once the provider is known, and what a
    caller with a provider name but no group name calls directly.

    `provider` in `BUILTIN_PROVIDERS` is never refused and the record is
    never read for it. An unreadable or malformed record (`RecordError`) is
    treated as no provider enabled — fail closed, same as an absent file,
    rather than trusting a record that could not be parsed."""
    if provider in BUILTIN_PROVIDERS:
        return None
    try:
        enabled = read_enabled_providers(record_path=record_path)
    except RecordError:
        enabled = frozenset()
    if provider in enabled:
        return None
    return (
        f"model {resolved_model} is served by provider {provider}, which this "
        f"install has not enabled. The operator enables it with: "
        f"sudo /opt/builder/libexec/model-provider enable {provider}"
    )


def refusal(resolved_model: str, *, record_path: "Path | None" = None) -> "str | None":
    """None when `resolved_model` may be dispatched; otherwise the refusal
    message naming the model, its provider and the command that enables it.

    `resolved_model` is the exact gateway group name (GATEWAY_MODEL_GROUPS'
    value) — never a raw provider-prefixed literal. An id MODEL_PROVIDERS
    does not cover — an Anthropic or Codex model, or any id this map simply
    does not govern — returns None: nothing here refuses what it does not
    know about. A gateway-prefixed literal with no group entry is a
    different case, not covered by that "does not govern" sentence: it is
    still a real gateway dispatch target, and the caller that knows this is
    one must resolve its provider itself and call `refusal_for_provider`
    directly, never this function (round 1's defect — see CQ·668 round 2)."""
    provider = MODEL_PROVIDERS.get(resolved_model)
    if provider is None:
        return None
    return refusal_for_provider(provider, resolved_model, record_path=record_path)
