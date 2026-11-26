#!/usr/bin/env python3
"""Render the gateway's active configuration from the base config plus the
provider fragments the model-providers record enables (CQ·670 / E34).

gateway/llm-gateway-run.sh runs this on every start, before it execs LiteLLM,
against the PINNED copy install.sh makes (ARCH-116) — so this module imports
nothing from lib/agent-platform and takes the record path, the base config
path and the fragments directory as plain arguments rather than resolving them
itself. PyYAML is the only dependency, already present in the gateway's venv.

The record at /opt/builder/config/model-providers (written by a separate
change) is read directly here: each non-blank line is tab-separated
`provider\toperator\ttime`. A provider named by a line is enabled; the file's
absence means no provider beyond the base (Anthropic, OpenAI) is enabled. A
malformed line, a fragment that fails to parse, or an enabled provider with
no matching fragment is refused (exit 78) rather than starting on a fuller
configuration than the record enables.
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

DEFAULT_RECORD_PATH = Path("/opt/builder/config/model-providers")


class RenderError(Exception):
    """A malformed record, an unparseable fragment, or an unknown provider name."""


def read_enabled_providers(record_path: Path) -> set[str]:
    """The provider names the model-providers record enables.

    No file at `record_path` means no provider is enabled — a fresh install,
    or one that has never enabled anything, renders the base alone. A line
    that is not exactly 3 tab-separated fields (provider, operator, time), or
    whose provider field is empty, is malformed."""
    if not record_path.exists():
        return set()
    providers: set[str] = set()
    for lineno, line in enumerate(record_path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != 3 or not fields[0]:
            raise RenderError(
                f"{record_path}:{lineno}: expected 3 tab-separated fields "
                f"(provider, operator, time), got {line!r}"
            )
        providers.add(fields[0])
    return providers


def _fallback_targets_enabled(entry: dict, group_names: set[str]) -> bool:
    """A `fallbacks` entry is `{source_group: [target_group, ...]}`. It survives
    the merge only when the source and every target name a model group present
    in the merged model_list — the same enablement that filters model_list also
    governs which fallback can fire, so a disabled provider's group is never a
    hop, whether it was named by the base or by an enabled fragment."""
    for source, targets in entry.items():
        if source not in group_names:
            return False
        if any(target not in group_names for target in targets):
            return False
    return True


def render(base_path: Path, providers_dir: Path, enabled: set[str]) -> dict:
    """The merged active configuration: the base plus each enabled provider's
    fragment, with any fallback left dangling by a disabled provider dropped."""
    base = yaml.safe_load(base_path.read_text()) or {}
    model_list = list(base.get("model_list") or [])
    router_settings = dict(base.get("router_settings") or {})
    model_group_alias = dict(router_settings.get("model_group_alias") or {})
    fallbacks = list(router_settings.get("fallbacks") or [])

    for provider in sorted(enabled):
        frag_path = providers_dir / f"{provider}.yaml"
        if not frag_path.exists():
            raise RenderError(
                f"enabled provider {provider!r} has no fragment at {frag_path}"
            )
        try:
            fragment = yaml.safe_load(frag_path.read_text()) or {}
        except yaml.YAMLError as exc:
            raise RenderError(f"{frag_path}: {exc}") from exc
        model_list.extend(fragment.get("model_list") or [])
        frag_router = fragment.get("router_settings") or {}
        model_group_alias.update(frag_router.get("model_group_alias") or {})
        fallbacks.extend(frag_router.get("fallbacks") or [])

    base["model_list"] = model_list
    group_names = {entry.get("model_name") for entry in model_list}
    if model_group_alias:
        router_settings["model_group_alias"] = model_group_alias
    router_settings["fallbacks"] = [
        entry for entry in fallbacks if _fallback_targets_enabled(entry, group_names)
    ]
    base["router_settings"] = router_settings
    return base


def main(argv: list[str]) -> int:
    if len(argv) not in (3, 4):
        print(
            "usage: render_config.py <base config.yaml> <providers dir> "
            "<output path> [model-providers record path]",
            file=sys.stderr,
        )
        return 78
    base_path, providers_dir, out_path = Path(argv[0]), Path(argv[1]), Path(argv[2])
    record_path = Path(argv[3]) if len(argv) == 4 else DEFAULT_RECORD_PATH
    try:
        enabled = read_enabled_providers(record_path)
        active = render(base_path, providers_dir, enabled)
    except RenderError as exc:
        print(f"render_config: {exc}", file=sys.stderr)
        return 78
    out_path.write_text(yaml.safe_dump(active, sort_keys=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
