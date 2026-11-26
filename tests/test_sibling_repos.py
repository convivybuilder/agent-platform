"""Tests for lib/agent-platform/sibling_repos.py (CQ·707).

Every repo/crew name below is synthetic — made up for this file, naming no real
Convivy crew — per the task's own instruction to use synthetic names throughout.
"""
from __future__ import annotations

import json

import pytest

import projects
import sibling_repos as SR


def _write_registry(tmp_path, monkeypatch, raw):
    """Point the loader at a crafted registry and clear the load cache so the
    write takes effect immediately — the same helper `test_projects.py`'s own
    `_write_registry` is."""
    path = tmp_path / "projects.json"
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(projects, "PROJECTS_JSON", path)
    projects._load_raw.cache_clear()


def _unit(repo, *, entity=None):
    unit = {
        "class": "project", "display": repo, "owner": "test-owner",
        "home_dir": f"<root>/{repo}", "dirs": [], "crew": repo,
        "lifecycle": "active", "products": [], "repos": [repo], "aliases": [],
        "kb": "local", "task_text_public": False, "overnight": False,
    }
    if entity is not None:
        unit["entity"] = entity
    return unit


_DISPATCH_REPO = "synth-dispatch-repo"
_SIBLING_REPO = "synth-sibling-tools"


def _same_entity_registry(tmp_path, monkeypatch):
    _write_registry(tmp_path, monkeypatch, {
        "synth-dispatch-crew": _unit(_DISPATCH_REPO, entity="synth-entity"),
        "synth-sibling-crew": _unit(_SIBLING_REPO, entity="synth-entity"),
    })


def test_declares_the_sibling_a_matching_rule_names(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(python3.11 ../{_SIBLING_REPO}/check_dimensions.py)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == (_SIBLING_REPO,)
    assert SR.sibling_rules((rule,), _DISPATCH_REPO) == (rule,)


def test_the_wildcard_form_also_declares_the_sibling(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(python3.11 ../{_SIBLING_REPO}/check_dimensions.py:*)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == (_SIBLING_REPO,)
    assert SR.sibling_rules((rule,), _DISPATCH_REPO) == (rule,)


def test_python3_bare_interpreter_also_counts(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(python3 ../{_SIBLING_REPO}/check_dimensions.py)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == (_SIBLING_REPO,)


def test_an_unregistered_repo_declares_nothing(tmp_path, monkeypatch):
    _write_registry(tmp_path, monkeypatch, {
        "synth-dispatch-crew": _unit(_DISPATCH_REPO, entity="synth-entity"),
    })
    rule = "Bash(python3.11 ../synth-unregistered-repo/check.py)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == ()
    assert SR.sibling_rules((rule,), _DISPATCH_REPO) == ()


def test_a_different_entity_declares_nothing(tmp_path, monkeypatch):
    _write_registry(tmp_path, monkeypatch, {
        "synth-dispatch-crew": _unit(_DISPATCH_REPO, entity="synth-entity-a"),
        "synth-sibling-crew": _unit(_SIBLING_REPO, entity="synth-entity-b"),
    })
    rule = f"Bash(python3.11 ../{_SIBLING_REPO}/check.py)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == ()


def test_no_entity_at_all_declares_nothing(tmp_path, monkeypatch):
    """Neither repo carries an `entity` field — both resolve to `None`, which
    must never read as "the same entity" (the derivation's own stated scope
    limit: both entities must be real and equal)."""
    _write_registry(tmp_path, monkeypatch, {
        "synth-dispatch-crew": _unit(_DISPATCH_REPO),
        "synth-sibling-crew": _unit(_SIBLING_REPO),
    })
    rule = f"Bash(python3.11 ../{_SIBLING_REPO}/check.py)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == ()


def test_the_dispatch_repo_itself_declares_nothing(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(python3.11 ../{_DISPATCH_REPO}/check.py)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == ()


def test_a_non_interpreter_command_declares_nothing(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(bash ../{_SIBLING_REPO}/check.sh)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == ()


def test_an_absolute_path_declares_nothing(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(python3.11 /{_SIBLING_REPO}/check.py)"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == ()


# --- path traversal past `../<repo>/` (CQ·707 round 2, blocking finding) ----
#
# `_SIBLING_RULE_RE`'s own `path` group only enforced "no `)`", so a rule whose
# path carries its own `..`/`.` segment, an empty segment, or a leading `/`
# could derive a sibling and carry its `:*` grant past the named repo
# entirely. Each shape below must declare no sibling and add no rule.

@pytest.mark.parametrize("bad_path", [
    f"../{_SIBLING_REPO}/../../anything",
    f"../{_SIBLING_REPO}/check.py/../../x",
    f"../{_SIBLING_REPO}/./check.py",
    f"../{_SIBLING_REPO}//check.py",
    f"../{_SIBLING_REPO}/check.py/",
])
def test_a_traversal_shaped_path_declares_nothing(tmp_path, monkeypatch, bad_path):
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(python3.11 {bad_path})"
    assert SR.declared_siblings((rule,), _DISPATCH_REPO) == ()
    assert SR.sibling_rules((rule,), _DISPATCH_REPO) == ()
    rule_wildcard = f"Bash(python3.11 {bad_path}:*)"
    assert SR.declared_siblings((rule_wildcard,), _DISPATCH_REPO) == ()
    assert SR.sibling_rules((rule_wildcard,), _DISPATCH_REPO) == ()


def test_no_dispatch_repo_declares_nothing(tmp_path, monkeypatch):
    """`dispatch_repo=None` (no `--on` bound) must fail closed, never read as
    "every rule qualifies"."""
    _same_entity_registry(tmp_path, monkeypatch)
    rule = f"Bash(python3.11 ../{_SIBLING_REPO}/check.py)"
    assert SR.declared_siblings((rule,), None) == ()


def test_a_non_sibling_rule_among_others_is_the_only_one_dropped(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    sibling_rule = f"Bash(python3.11 ../{_SIBLING_REPO}/check.py)"
    other_rules = ("Bash(git diff:*)", "Read", "mcp__kb__kb_get")
    tools = (*other_rules, sibling_rule)
    assert SR.declared_siblings(tools, _DISPATCH_REPO) == (_SIBLING_REPO,)
    assert SR.sibling_rules(tools, _DISPATCH_REPO) == (sibling_rule,)


def test_no_tools_at_all_declares_nothing(tmp_path, monkeypatch):
    _same_entity_registry(tmp_path, monkeypatch)
    assert SR.declared_siblings((), _DISPATCH_REPO) == ()
    assert SR.declared_siblings(None, _DISPATCH_REPO) == ()
