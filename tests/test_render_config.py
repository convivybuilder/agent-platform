"""gateway/render_config.py (CQ·670 / E34): merging the base gateway config with
whatever provider fragments the model-providers record enables into the active
configuration LiteLLM actually reads. Synthetic provider names and fixtures
throughout — none of this reads the real gateway/config.yaml or gateway/providers/.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_render_config():
    spec = importlib.util.spec_from_file_location(
        "render_config", REPO / "gateway" / "render_config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def rc():
    return _load_render_config()


BASE_GPT5_ONLY = """
model_list:
  - model_name: gpt5
    litellm_params:
      model: openai/gpt-5
router_settings:
  fallbacks: []
"""


def _write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


# --- read_enabled_providers --------------------------------------------------


def test_read_enabled_providers_absent_file_enables_nothing(rc, tmp_path):
    assert rc.read_enabled_providers(tmp_path / "does-not-exist") == set()


def test_read_enabled_providers_reads_the_tab_separated_record(rc, tmp_path):
    record = _write(tmp_path / "model-providers",
                     "deepseek\tsynthetic-operator\t2026-11-01T00:00:00Z\n"
                     "moonshot\tsynthetic-operator\t2026-11-02T00:00:00Z\n")
    assert rc.read_enabled_providers(record) == {"deepseek", "moonshot"}


def test_read_enabled_providers_skips_blank_lines(rc, tmp_path):
    record = _write(tmp_path / "model-providers",
                     "\ndeepseek\tsynthetic-operator\t2026-11-01T00:00:00Z\n\n")
    assert rc.read_enabled_providers(record) == {"deepseek"}


@pytest.mark.parametrize("line", [
    "deepseek\tsynthetic-operator",            # only 2 fields
    "deepseek\tsynthetic-operator\ttime\tx",    # 4 fields
    "\tsynthetic-operator\t2026-11-01T00:00:00Z",  # empty provider field
])
def test_read_enabled_providers_refuses_a_malformed_line(rc, tmp_path, line):
    record = _write(tmp_path / "model-providers", line + "\n")
    with pytest.raises(rc.RenderError):
        rc.read_enabled_providers(record)


# --- render: fresh install / absent record -----------------------------------


def test_render_with_no_providers_enabled_is_the_base_alone(rc, tmp_path):
    """Definition-of-done line 1: a fresh install's active configuration lists
    only the base's (Anthropic + OpenAI) model groups."""
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    active = rc.render(base, providers_dir, enabled=set())
    assert [e["model_name"] for e in active["model_list"]] == ["gpt5"]
    assert active["router_settings"]["fallbacks"] == []


# --- render: enabling a provider adds its fragment's groups ------------------


def test_render_adds_an_enabled_providers_model_list(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    _write(providers_dir / "deepseek.yaml", """
model_list:
  - model_name: deepseek
    litellm_params:
      model: deepseek/deepseek-flash
""")
    active = rc.render(base, providers_dir, enabled={"deepseek"})
    names = {e["model_name"] for e in active["model_list"]}
    assert names == {"gpt5", "deepseek"}


def test_render_merges_a_fragments_model_group_alias(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    _write(providers_dir / "deepseek.yaml", """
model_list:
  - model_name: deepseek
    litellm_params:
      model: deepseek/deepseek-flash
router_settings:
  model_group_alias:
    "deepseek/deepseek-flash": "deepseek"
""")
    active = rc.render(base, providers_dir, enabled={"deepseek"})
    assert active["router_settings"]["model_group_alias"] == {
        "deepseek/deepseek-flash": "deepseek"
    }


def test_render_refuses_an_enabled_provider_with_no_fragment(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    with pytest.raises(rc.RenderError):
        rc.render(base, providers_dir, enabled={"no-such-provider"})


def test_render_refuses_a_fragment_that_fails_to_parse(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    _write(providers_dir / "broken.yaml", "model_list: [this is not: valid: yaml")
    with pytest.raises(rc.RenderError):
        rc.render(base, providers_dir, enabled={"broken"})


# --- render: a disabled provider's fallback target is dropped ---------------


def test_render_drops_a_fallback_whose_target_provider_is_disabled(rc, tmp_path):
    """Definition-of-done line 4: with DeepSeek enabled and Moonshot disabled, a
    fragment-declared deepseek-to-kimi fallback is dropped — kimi's model group
    is absent from the merged model_list because moonshot's fragment is never
    read, so the fallback naming it can never fire."""
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    _write(providers_dir / "deepseek.yaml", """
model_list:
  - model_name: deepseek
    litellm_params:
      model: deepseek/deepseek-flash
router_settings:
  fallbacks:
    - deepseek: ["kimi"]
""")
    _write(providers_dir / "moonshot.yaml", """
model_list:
  - model_name: kimi
    litellm_params:
      model: moonshot/kimi-k2.6
""")

    # moonshot disabled: kimi's group is absent, so the fallback is dropped.
    active = rc.render(base, providers_dir, enabled={"deepseek"})
    assert active["router_settings"]["fallbacks"] == []

    # moonshot also enabled: both groups exist, so the fallback survives.
    active_both = rc.render(base, providers_dir, enabled={"deepseek", "moonshot"})
    assert active_both["router_settings"]["fallbacks"] == [{"deepseek": ["kimi"]}]


def test_render_drops_a_base_fallback_whose_source_group_is_disabled(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", """
model_list:
  - model_name: gpt5
    litellm_params:
      model: openai/gpt-5
router_settings:
  fallbacks:
    - deepseek: ["gpt5"]
""")
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    active = rc.render(base, providers_dir, enabled=set())
    assert active["router_settings"]["fallbacks"] == []


# --- main(): the CLI wrapper, including the exit-78 refusal -----------------


def test_main_writes_the_rendered_config_and_exits_0(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    out = tmp_path / "active-config.yaml"
    record = _write(tmp_path / "model-providers", "")
    rc_code = rc.main([str(base), str(providers_dir), str(out), str(record)])
    assert rc_code == 0
    assert out.exists()
    import yaml
    written = yaml.safe_load(out.read_text())
    assert [e["model_name"] for e in written["model_list"]] == ["gpt5"]


def test_main_exits_78_on_a_malformed_record(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    out = tmp_path / "active-config.yaml"
    record = _write(tmp_path / "model-providers", "bad\tline\n")
    rc_code = rc.main([str(base), str(providers_dir), str(out), str(record)])
    assert rc_code == 78
    assert not out.exists()


def test_main_exits_78_on_an_enabled_provider_with_no_fragment(rc, tmp_path):
    base = _write(tmp_path / "config.yaml", BASE_GPT5_ONLY)
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    out = tmp_path / "active-config.yaml"
    record = _write(tmp_path / "model-providers",
                     "no-such-provider\tsynthetic-operator\t2026-11-01T00:00:00Z\n")
    rc_code = rc.main([str(base), str(providers_dir), str(out), str(record)])
    assert rc_code == 78
    assert not out.exists()
