"""bin/agentctl's model-provider gate — CQ·668, slice 2 of E34.

Slice 1 (CQ·667, merged) built the record and the resolver
(`model_providers.refusal`) with nothing calling it. This slice wires it in
at the four sites the build plan names (`agent-platform/architecture/
e34-model-provider-enablement-build-plan`):

  1. the roster default, before the first read of the effective model in
     `_spawn_dispatch` — the one path `_spawn_override_preflight` never
     sees, since no override changes anything there.
  2. `_spawn_override_preflight`, before the credential check — covers both
     an explicit `--model` override and a work item's `model_choice`
     (`origin_exempt=True`), so a missing gateway key can never mask the
     refusal naming the disabled provider.
  3. the ARCH-378 fail-over blocks, since `fallback_model_for` can target
     deepseek for an Anthropic-direct run whose floor and origin both permit
     the hop.
  4. `agentctl models`' listing (`_list_models`), which must never offer a
     model a dispatch would then refuse.

This test environment carries no `/opt/builder/config/model-providers`
record (confirmed: `ls /opt/builder/config/model-providers` fails here), so
`model_providers.refusal` fails closed for every non-builtin provider unless
a test explicitly repoints `MP._RECORD_PATH` at one it wrote under
`tmp_path`. Every test below does that repoint itself rather than relying on
that absence, so none depends on what this machine happens to have
installed.

Every refusal assertion in this file failed against the code before this
slice: `_spawn_override_preflight` had no provider condition at all (model
`deepseek/deepseek-flash` passed straight to the credential check),
`_spawn_dispatch` never read `model_providers` before its Codex check, the
ARCH-378 fail-over block had only its own two conditions, and `_list_models`
listed every alias/tier id unconditionally. Confirmed by running this file
against a copy of `bin/agentctl` saved before this slice's edits.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _stub_default_profile_listing(agentctl, monkeypatch):
    """Same stub `test_agentctl.py` applies to every test in that file
    (`_stub_default_profile_listing`): `default_profile`'s one Library read
    defaults to an empty listing here too, so a `cmd_spawn`-level test below
    never reaches the real Library or the real `~/.orient-control/
    agent-platform-token`."""
    from conftest import stub_profile_listing
    stub_profile_listing(agentctl, monkeypatch)


def _cmd_spawn_args(*, model, reason):
    import types
    return types.SimpleNamespace(
        agent="reviewer", task="t", on="widget-crew", profile=None,
        agents_dir=None, parent=None, pr=None, review_sha=None,
        model=model, reason=reason,
    )


# --- _spawn_override_preflight: the explicit --model and work-item-model path ---

def test_preflight_blocks_a_disabled_provider_before_the_credential_check(
        agentctl, monkeypatch, tmp_path):
    """Condition 2 (new) wins over condition 3 (credential) and condition 4
    (reachability): a missing gateway key or an unreachable gateway must
    never mask the refusal naming the disabled provider and the command that
    enables it."""
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    def _unreached(*a, **kw):
        raise AssertionError("credential/reachability must not run once the "
                             "provider gate refused")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", _unreached)
    monkeypatch.setattr(agentctl, "_gateway_reachable", _unreached)

    refusal = agentctl._spawn_override_preflight(model="deepseek/deepseek-flash", parent=None)
    assert refusal == (
        "model deepseek is served by provider deepseek, which this install "
        "has not enabled. The operator enables it with: "
        "sudo /opt/builder/libexec/model-provider enable deepseek"
    )


def test_preflight_blocks_a_disabled_provider_for_a_work_item_model_too(
        agentctl, monkeypatch, tmp_path):
    """`origin_exempt=True` (the work-item `model_choice` path) skips ONLY
    the origin condition — the provider gate still runs, because an
    operator's choice can still name a model whose provider this install has
    not enabled."""
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    refusal = agentctl._spawn_override_preflight(
        model="moonshot/kimi-k2.6", parent=None, origin_exempt=True)
    assert refusal is not None
    assert "sudo /opt/builder/libexec/model-provider enable moonshot" in refusal


def test_preflight_permits_an_enabled_providers_model(agentctl, monkeypatch, tmp_path):
    record = tmp_path / "model-providers"
    record.write_text("deepseek\ttest-operator\t2026-11-10T00:00:00Z\n")
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", record)
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", lambda: "vk-test")
    monkeypatch.setattr(agentctl, "_gateway_reachable", lambda **kw: True)
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)

    assert agentctl._spawn_override_preflight(
        model="deepseek/deepseek-flash", parent=None) is None


def test_preflight_still_skips_the_provider_gate_for_a_claude_direct_model(
        agentctl, monkeypatch, tmp_path):
    """Non-gateway models never read the provider record at all (perf: the
    overwhelming majority of dispatches are Claude-direct)."""
    def _unreached(*a, **kw):
        raise AssertionError("the provider record must not be read for a "
                             "Claude-direct model")
    monkeypatch.setattr(agentctl.MP, "refusal", _unreached)
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)

    assert agentctl._spawn_override_preflight(model="claude-opus-5", parent=None) is None


# --- an unmapped gateway literal: no exact GATEWAY_MODEL_GROUPS entry --------
#
# Round 1's `_provider_refusal_for` forwarded a literal like
# "deepseek/deepseek-chat" to `MP.refusal()` raw once it missed
# `GATEWAY_MODEL_GROUPS`, which always misses `MODEL_PROVIDERS` too (keyed on
# group names, never a provider-prefixed literal) and returns None — no
# refusal, for any provider, enabled or not. These pin the fix: the provider
# is resolved from the literal's own prefix instead (reviewer and
# security-reviewer, PR #1181 round 1).

def test_preflight_blocks_an_unmapped_gateway_literal_by_its_prefix(
        agentctl, monkeypatch, tmp_path):
    """`deepseek/deepseek-chat` is not one of the three DeepSeek literals in
    `GATEWAY_MODEL_GROUPS`, but it is still a real gateway dispatch target —
    `is_gateway_model` prefix-matches it and `claude_model_arg` passes it
    through unchanged — so it is refused by provider, same as a mapped
    literal."""
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    def _unreached(*a, **kw):
        raise AssertionError("credential/reachability must not run once the "
                             "provider gate refused")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", _unreached)
    monkeypatch.setattr(agentctl, "_gateway_reachable", _unreached)

    refusal = agentctl._spawn_override_preflight(
        model="deepseek/deepseek-chat", parent=None)
    assert refusal is not None
    assert "sudo /opt/builder/libexec/model-provider enable deepseek" in refusal


def test_preflight_blocks_an_unmapped_gateway_literal_for_a_work_item_model_too(
        agentctl, monkeypatch, tmp_path):
    """The same unmapped literal, read off a work item's `model_choice`
    (`origin_exempt=True`) rather than `--model` — the provider gate still
    runs and still refuses it."""
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    refusal = agentctl._spawn_override_preflight(
        model="deepseek/deepseek-chat", parent=None, origin_exempt=True)
    assert refusal is not None
    assert "sudo /opt/builder/libexec/model-provider enable deepseek" in refusal


def test_preflight_blocks_an_openrouter_literal_with_no_group_entry(
        agentctl, monkeypatch, tmp_path):
    """`openrouter/` is a live `GATEWAY_MODEL_PREFIXES` entry with zero
    `GATEWAY_MODEL_GROUPS`/`MODEL_PROVIDERS`/`gateway/config.yaml` entries —
    it names no single provider. A literal under it with no exact group
    entry is refused outright: the gate cannot tell whose model it is, and
    guessing would defeat the point of asking."""
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    def _unreached(*a, **kw):
        raise AssertionError("credential/reachability must not run once the "
                             "provider gate refused")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", _unreached)
    monkeypatch.setattr(agentctl, "_gateway_reachable", _unreached)

    refusal = agentctl._spawn_override_preflight(
        model="openrouter/some-widget-model", parent=None)
    assert refusal is not None
    assert "openrouter/some-widget-model" in refusal


@pytest.mark.parametrize("literal,provider", [
    ("moonshot/kimi-widget", "moonshot"),
    ("zai/glm-widget", "zai"),
])
def test_preflight_an_unmapped_literal_follows_its_providers_enabled_state(
        agentctl, monkeypatch, tmp_path, literal, provider):
    """An unmapped literal under a single-provider prefix is refused while
    that provider is disabled and permitted once it's enabled — the same
    enabled-state dependency a mapped literal already has (not a fixed
    refusal that ignores the record)."""
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", lambda: "vk-test")
    monkeypatch.setattr(agentctl, "_gateway_reachable", lambda **kw: True)
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)

    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")
    disabled = agentctl._spawn_override_preflight(model=literal, parent=None)
    assert disabled is not None
    assert f"enable {provider}" in disabled

    record = tmp_path / "model-providers"
    record.write_text(f"{provider}\ttest-operator\t2026-11-10T00:00:00Z\n")
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", record)
    assert agentctl._spawn_override_preflight(model=literal, parent=None) is None


def test_preflight_permits_an_unmapped_openai_prefixed_literal_with_no_record(
        agentctl, monkeypatch, tmp_path):
    """`openai/` is the one multi-model prefix where the fallback provider
    (openai, always enabled) is correct for every literal that reaches this
    fallback — the one gateway literal actually served by a DIFFERENT
    provider behind this prefix (mimo/Xiaomi) is an exact
    `GATEWAY_MODEL_GROUPS` key and never reaches it."""
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", lambda: "vk-test")
    monkeypatch.setattr(agentctl, "_gateway_reachable", lambda **kw: True)
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    assert agentctl._spawn_override_preflight(
        model="openai/some-new-widget-model", parent=None) is None


# --- _spawn_dispatch: the roster-default path (no --model override) ----------

def test_cmd_spawn_model_override_to_a_disabled_provider_is_refused_with_no_side_effect(
        agentctl, monkeypatch, capsys, tmp_path):
    """`--model deepseek` exits 2, naming the command — with no run id, no
    run directory, no credential read and no connection attempt."""
    monkeypatch.setattr(agentctl, "_warn_deployed_tree", lambda: None)
    monkeypatch.setattr(agentctl, "_spawn_lib_gate", lambda: None)
    monkeypatch.setattr(agentctl, "resolve_agent",
                        lambda name, repo=None, agents_dir=None: {"model_alias": "sonnet"})
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    def _unreached(*a, **kw):
        raise AssertionError("must refuse before any credential, reachability "
                             "or run-dir/registry side effect")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", _unreached)
    monkeypatch.setattr(agentctl, "_gateway_reachable", _unreached)
    monkeypatch.setattr(agentctl.R, "can_spawn", _unreached)
    monkeypatch.setattr(agentctl.T, "new_run_id", _unreached)

    args = _cmd_spawn_args(model="deepseek", reason="testing")
    rc = agentctl.cmd_spawn(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "sudo /opt/builder/libexec/model-provider enable deepseek" in err


def test_cmd_spawn_model_override_to_an_unmapped_gateway_literal_is_refused_with_no_side_effect(
        agentctl, monkeypatch, capsys, tmp_path):
    """`--model deepseek/deepseek-chat` — a real gateway literal that is not
    one of the three mapped DeepSeek ids — exits 2, naming the command, with
    no run id, run directory, credential read or connection attempt."""
    monkeypatch.setattr(agentctl, "_warn_deployed_tree", lambda: None)
    monkeypatch.setattr(agentctl, "_spawn_lib_gate", lambda: None)
    monkeypatch.setattr(agentctl, "resolve_agent",
                        lambda name, repo=None, agents_dir=None: {"model_alias": "sonnet"})
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    def _unreached(*a, **kw):
        raise AssertionError("must refuse before any credential, reachability "
                             "or run-dir/registry side effect")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", _unreached)
    monkeypatch.setattr(agentctl, "_gateway_reachable", _unreached)
    monkeypatch.setattr(agentctl.R, "can_spawn", _unreached)
    monkeypatch.setattr(agentctl.T, "new_run_id", _unreached)

    args = _cmd_spawn_args(model="deepseek/deepseek-chat", reason="testing")
    rc = agentctl.cmd_spawn(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "sudo /opt/builder/libexec/model-provider enable deepseek" in err


def test_cmd_spawn_roster_default_on_a_disabled_provider_is_refused_with_no_side_effect(
        agentctl, monkeypatch, capsys, tmp_path):
    """A plain dispatch of an agent whose roster `model:` names a disabled
    provider — no `--model` at all — refuses the same way. This is the path
    `_spawn_override_preflight` never sees (no override changes the model),
    the gap the build plan calls out by name."""
    monkeypatch.setattr(agentctl, "_warn_deployed_tree", lambda: None)
    monkeypatch.setattr(agentctl, "_spawn_lib_gate", lambda: None)
    monkeypatch.setattr(agentctl, "resolve_agent",
                        lambda name, repo=None, agents_dir=None: {"model_alias": "deepseek"})
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    def _unreached(*a, **kw):
        raise AssertionError("must refuse before any credential, reachability "
                             "or run-dir/registry side effect")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", _unreached)
    monkeypatch.setattr(agentctl, "_gateway_reachable", _unreached)
    monkeypatch.setattr(agentctl.R, "can_spawn", _unreached)
    monkeypatch.setattr(agentctl.T, "new_run_id", _unreached)

    args = _cmd_spawn_args(model=None, reason=None)
    rc = agentctl.cmd_spawn(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "sudo /opt/builder/libexec/model-provider enable deepseek" in err


def test_cmd_spawn_roster_default_on_an_enabled_provider_passes_the_gate(
        agentctl, monkeypatch, tmp_path):
    """The mirror case: enabling the provider clears the gate and execution
    proceeds past it (into R.can_spawn, stubbed to stop the test cheaply
    right after)."""
    monkeypatch.setattr(agentctl, "_warn_deployed_tree", lambda: None)
    monkeypatch.setattr(agentctl, "_spawn_lib_gate", lambda: None)
    monkeypatch.setattr(agentctl, "resolve_agent",
                        lambda name, repo=None, agents_dir=None: {"model_alias": "deepseek"})
    record = tmp_path / "model-providers"
    record.write_text("deepseek\ttest-operator\t2026-11-10T00:00:00Z\n")
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", record)
    reached = {}
    def _mark_reached(*a, **kw):
        reached["yes"] = True
        return False, [], "stopped here on purpose"
    monkeypatch.setattr(agentctl.R, "can_spawn", _mark_reached)

    args = _cmd_spawn_args(model=None, reason=None)
    agentctl.cmd_spawn(args)
    assert reached.get("yes"), "an enabled provider's roster default must pass the gate"


def test_cmd_spawn_override_away_from_a_disabled_default_is_not_refused(
        agentctl, monkeypatch, tmp_path):
    """The roster default is disabled, but the operator's own `--model`
    moves OFF it (to an Anthropic model that never runs deepseek) — the
    dispatch must not be refused for a model it will never run. Isolated to
    the provider gate alone: `_model_override_refusal` (the unrelated
    autonomous-origin condition `_spawn_override_preflight` also checks) is
    stubbed permissive, the same way `test_spawn_override_preflight_permits_
    when_all_four_pass` isolates it in `tests/test_agentctl.py`."""
    monkeypatch.setattr(agentctl, "_warn_deployed_tree", lambda: None)
    monkeypatch.setattr(agentctl, "_spawn_lib_gate", lambda: None)
    monkeypatch.setattr(agentctl, "resolve_agent",
                        lambda name, repo=None, agents_dir=None: {"model_alias": "deepseek"})
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")
    reached = {}
    def _mark_reached(*a, **kw):
        reached["yes"] = True
        return False, [], "stopped here on purpose"
    monkeypatch.setattr(agentctl.R, "can_spawn", _mark_reached)

    args = _cmd_spawn_args(model="opus", reason="avoid the disabled default")
    agentctl.cmd_spawn(args)
    assert reached.get("yes"), "an override off the disabled default must not be refused for it"


# --- agentctl models: the listing must never offer a model that would refuse -

def test_list_models_excludes_a_disabled_providers_model(agentctl, monkeypatch, tmp_path):
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")
    listed = {m["model"] for m in agentctl._list_models()}
    assert "deepseek/deepseek-flash" not in listed
    assert "moonshot/kimi-k2.6" not in listed
    # builtin (openai) and Anthropic-direct models are never gated
    assert "openai/gpt-5" in listed
    assert "claude-opus-5-5" in listed


def test_list_models_includes_an_enabled_providers_model(agentctl, monkeypatch, tmp_path):
    record = tmp_path / "model-providers"
    record.write_text("deepseek\ttest-operator\t2026-11-10T00:00:00Z\n")
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", record)
    listed = {m["model"] for m in agentctl._list_models()}
    assert "deepseek/deepseek-flash" in listed
    # moonshot stays disabled — enabling one provider doesn't enable another
    assert "moonshot/kimi-k2.6" not in listed
