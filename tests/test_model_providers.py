"""lib/agent-platform/model_providers.py — CQ·667 slice 1 of E34.

This slice builds the record, the resolver and the enable/disable tool with
nothing calling `refusal()` yet. These tests pin the resolver's own contract:
the record format (definition-of-done line 5: a line holds provider, operator
and time), an absent record meaning built-in providers only, `mimo` resolving
to xiaomi rather than openai (gateway/config.yaml serves it behind an
`openai/` prefix despite being Xiaomi), a malformed/unreadable record failing
closed, and the path having no environment override — only the `record_path`
keyword a test passes explicitly.

Every test here failed before this slice with a collection-time
`ModuleNotFoundError: No module named 'model_providers'`, since the module
did not exist on main at c028f9044 (confirmed by running this file against
that commit before writing model_providers.py).
"""
from __future__ import annotations

from pathlib import Path

import pytest

import model_providers as MP


def _write_record(path: Path, *lines: tuple[str, str, str]) -> None:
    path.write_text("".join(f"{p}\t{o}\t{t}\n" for p, o, t in lines))


def test_mimo_resolves_to_xiaomi_not_openai(tmp_path):
    record = tmp_path / "model-providers"
    message = MP.refusal("mimo", record_path=record)
    assert message is not None
    assert "provider xiaomi" in message
    assert "openai" not in message
    assert "enable xiaomi" in message


def test_exact_refusal_text_for_deepseek(tmp_path):
    record = tmp_path / "model-providers"
    assert MP.refusal("deepseek", record_path=record) == (
        "model deepseek is served by provider deepseek, which this install "
        "has not enabled. The operator enables it with: "
        "sudo /opt/builder/libexec/model-provider enable deepseek"
    )


def test_absent_record_means_builtin_providers_only(tmp_path):
    record = tmp_path / "does-not-exist"
    assert not record.exists()
    # gpt5/openai is always enabled — no record needed.
    assert MP.refusal("gpt5", record_path=record) is None
    # Every other provider is refused with no record at all.
    for resolved in ("deepseek", "deepseek-pro", "kimi", "kimi-code", "mimo", "glm"):
        assert MP.refusal(resolved, record_path=record) is not None
    assert MP.read_enabled_providers(record_path=record) == frozenset()


def test_record_holds_provider_operator_and_time_and_enables_dispatch(tmp_path):
    # DoD line 5: "Enabling DeepSeek writes the provider, operator and time
    # to the install's model configuration, and a --model deepseek dispatch
    # then succeeds."
    record = tmp_path / "model-providers"
    _write_record(record, ("deepseek", "probe-operator", "2026-11-10T05:22:11Z"))
    assert MP.read_enabled_providers(record_path=record) == frozenset({"deepseek"})
    assert MP.refusal("deepseek", record_path=record) is None
    # deepseek-pro shares deepseek's provider and is enabled by the same line.
    assert MP.refusal("deepseek-pro", record_path=record) is None
    # An unrelated provider is untouched by that one line.
    assert MP.refusal("kimi", record_path=record) is not None


def test_multiple_providers_enabled_at_once(tmp_path):
    record = tmp_path / "model-providers"
    _write_record(
        record,
        ("deepseek", "probe-operator", "2026-11-10T05:22:11Z"),
        ("moonshot", "probe-operator", "2026-11-10T05:22:11Z"),
    )
    assert MP.refusal("deepseek", record_path=record) is None
    assert MP.refusal("kimi", record_path=record) is None
    assert MP.refusal("kimi-code", record_path=record) is None
    assert MP.refusal("mimo", record_path=record) is not None
    assert MP.refusal("glm", record_path=record) is not None


@pytest.mark.parametrize("bad_line", [
    "deepseek\tprobe-operator\n",             # only two fields
    "deepseek\t\t2026-11-10T05:22:11Z\n",     # empty operator field
    "deepseek probe-operator 2026-11-10T05:22:11Z\n",  # no tabs at all
])
def test_a_malformed_line_raises_record_error_from_the_reader(tmp_path, bad_line):
    record = tmp_path / "model-providers"
    record.write_text(bad_line)
    with pytest.raises(MP.RecordError, match=str(record)):
        MP.read_enabled_providers(record_path=record)


def test_a_malformed_record_refuses_rather_than_trusting_it(tmp_path):
    # refusal() catches RecordError and treats it as nothing enabled — fail
    # closed on a record that could not be parsed, same as an absent one.
    record = tmp_path / "model-providers"
    record.write_text("deepseek\tprobe-operator\n")  # missing the time field
    assert MP.refusal("deepseek", record_path=record) is not None


def test_an_unreadable_record_refuses(tmp_path):
    record = tmp_path / "model-providers"
    _write_record(record, ("deepseek", "probe-operator", "2026-11-10T05:22:11Z"))
    record.chmod(0)
    try:
        assert MP.refusal("deepseek", record_path=record) is not None
    finally:
        record.chmod(0o644)  # so tmp_path cleanup can remove it


def test_claude_and_unmapped_ids_pass(tmp_path):
    record = tmp_path / "does-not-exist"
    for resolved in ("claude-opus-5-5", "claude-sonnet-5-5", "gpt-6-astra",
                      "codex-auto-review", "some-literal-this-map-does-not-cover"):
        assert MP.refusal(resolved, record_path=record) is None


def test_an_environment_variable_cannot_move_the_record_path(tmp_path, monkeypatch):
    real_record = tmp_path / "real-record"
    _write_record(real_record, ("deepseek", "probe-operator", "2026-11-10T05:22:11Z"))
    decoy_record = tmp_path / "decoy-record"
    decoy_record.write_text("")  # if this were read instead, deepseek would refuse

    monkeypatch.setattr(MP, "_RECORD_PATH", real_record)
    # A plausible name an operator might try, naming a file this module must
    # never consult — the only seam is the `record_path` keyword argument.
    monkeypatch.setenv("MODEL_PROVIDERS_RECORD_PATH", str(decoy_record))
    monkeypatch.setenv("MODEL_PROVIDERS_RECORD", str(decoy_record))

    assert MP.read_enabled_providers() == frozenset({"deepseek"})
    assert MP.refusal("deepseek") is None


def test_known_providers_excludes_the_builtin_one():
    assert MP.KNOWN_PROVIDERS == frozenset({"deepseek", "moonshot", "xiaomi", "zai"})
    assert MP.BUILTIN_PROVIDERS == frozenset({"openai"})
    assert "openai" not in MP.KNOWN_PROVIDERS


def test_refusal_for_provider_matches_refusal_for_a_mapped_group(tmp_path):
    """`refusal_for_provider` is what `refusal` calls once it has resolved a
    group to its provider — the two must agree for a group `refusal` already
    covers (CQ·668 round 2)."""
    record = tmp_path / "model-providers"
    assert (MP.refusal_for_provider("deepseek", "deepseek", record_path=record)
            == MP.refusal("deepseek", record_path=record))


def test_refusal_for_provider_never_refuses_a_builtin_provider(tmp_path):
    record = tmp_path / "does-not-exist"
    assert MP.refusal_for_provider("openai", "openai/some-widget-model",
                                    record_path=record) is None


def test_refusal_for_provider_follows_the_record_for_a_known_provider(tmp_path):
    record = tmp_path / "model-providers"
    assert MP.refusal_for_provider(
        "moonshot", "moonshot/kimi-widget", record_path=record) is not None
    _write_record(record, ("moonshot", "probe-operator", "2026-11-10T05:22:11Z"))
    assert MP.refusal_for_provider(
        "moonshot", "moonshot/kimi-widget", record_path=record) is None


def test_refusal_for_provider_names_the_literal_passed_in(tmp_path):
    record = tmp_path / "does-not-exist"
    message = MP.refusal_for_provider("zai", "zai/glm-widget", record_path=record)
    assert message == (
        "model zai/glm-widget is served by provider zai, which this install "
        "has not enabled. The operator enables it with: "
        "sudo /opt/builder/libexec/model-provider enable zai"
    )


def test_model_providers_covers_every_gateway_group_in_agentctl(agentctl):
    """A new gateway group lands here mapped before anything can resolve to
    it unmapped — read from bin/agentctl's real GATEWAY_MODEL_GROUPS table,
    never duplicated as a literal list that could drift from it."""
    gateway_groups = set(agentctl.GATEWAY_MODEL_GROUPS.values())
    missing = gateway_groups - set(MP.MODEL_PROVIDERS)
    assert not missing, (
        f"GATEWAY_MODEL_GROUPS has a group with no provider in MODEL_PROVIDERS: {missing}")
