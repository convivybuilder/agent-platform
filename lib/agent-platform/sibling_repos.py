"""A dispatched agent's declared sibling-repo read grant (CQ·707).

A reviewer's allow-list withholds every interpreter so a reviewer can never execute
code from the tree it is dispatched to distrust (`tool_policy.py`'s own `_LINT_ONLY`
comment). A dispatch-time checker script that lives in a SIBLING repo — a different
checkout than the one under review — is a different case: it is trusted code, read
at that sibling's own `origin/main`, never the reviewed tree. An agent definition
declares one by naming it directly in its own `tools:` grant, e.g.

    Bash(python3.11 ../nyh-arch-tools/check_dimensions.py)
    Bash(python3.11 ../nyh-arch-tools/check_dimensions.py:*)

`declared_siblings` is the one place that is read rather than trusted: a rule counts
only when its interpreter is one of `ALLOWED_INTERPRETERS`, its named repo is
registered, differs from the dispatch repo, and shares that repo's own entity
(`projects.entity_for_repo`) — never a bare "any word before a path" match. Anything
else — a different command shape, an absolute path, an unregistered repo, the
dispatch repo itself, a different entity, or an interpreter outside the named set —
declares no sibling, and this module grants nothing for it. Adding an interpreter to
`ALLOWED_INTERPRETERS` is a reviewed, named decision, not something a rule's own text
can request.
"""
from __future__ import annotations

import re

import projects

# The only commands a declared sibling rule's own interpreter may name. A small,
# explicit set rather than "any word before a path": a future interpreter needs a
# named reviewer to add it here before a declared rule naming it can grant anything.
ALLOWED_INTERPRETERS = frozenset({"python3", "python3.11"})

# `Bash(<interpreter> ../<repo>/<path>)` or the same with a trailing `:*`. The
# interpreter is a bare word (no `/`, no flags); the path must start with exactly
# one `../<repo>/` — no absolute path, and no extra `../` segment, which would make
# `repo` equal `..` and fail the "is it registered" check below rather than being
# special-cased here.
_SIBLING_RULE_RE = re.compile(
    r"^Bash\((?P<interp>[A-Za-z0-9_.-]+) \.\./(?P<repo>[^/]+)/(?P<path>[^)]+?)(?::\*)?\)$")


def _path_has_no_traversal(path: str) -> bool:
    """False iff `path` (the part after `../<repo>/`) carries a `.`/`..`
    segment, an empty segment (`//`, or a leading `/` — the first segment of
    a `/`-rooted path split this way is itself empty), or a trailing `/`.

    The regex's own `path` group only enforces "comes after `../<repo>/`" and
    "no `)`" — it does NOT stop `../<repo>/../../anything` from matching with
    `path = '../../anything'`, which carries this grant's `:*` past `<repo>`
    entirely, contradicting this module's own docstring ("no extra `../`
    segment ... anything else ... declares no sibling"). Checked segment by
    segment rather than with a single `..`-substring test, so a legitimate
    filename like `a..b/check.py` is not refused for containing the two
    characters `..` without them being a whole path segment."""
    return all(seg not in ("", ".", "..") for seg in path.split("/"))


def _sibling_repo_for_rule(rule: str, dispatch_repo: str | None) -> str | None:
    """The sibling repo name `rule` declares, or `None` when it declares none —
    see this module's own docstring for the exact conditions."""
    if not isinstance(rule, str):
        return None
    m = _SIBLING_RULE_RE.match(rule)
    if not m:
        return None
    if m.group("interp") not in ALLOWED_INTERPRETERS:
        return None
    if not _path_has_no_traversal(m.group("path")):
        return None
    repo = m.group("repo")
    if not dispatch_repo or repo == dispatch_repo:
        return None
    if projects.project_for_repo(repo) is None:
        return None
    dispatch_entity = projects.entity_for_repo(dispatch_repo)
    sibling_entity = projects.entity_for_repo(repo)
    if dispatch_entity is None or sibling_entity is None or dispatch_entity != sibling_entity:
        return None
    return repo


def sibling_rules(agent_tools: "tuple[str, ...] | list[str] | None",
                  dispatch_repo: str | None) -> tuple[str, ...]:
    """Every rule in `agent_tools` that declares a sibling repo, verbatim, in the
    order given — the exact strings `tool_policy.resolve` carries into an
    enforced agent's own allow-list. Never raises: a non-string entry, or any
    other shape `_sibling_repo_for_rule` cannot match, is simply not a sibling
    declaration."""
    return tuple(r for r in (agent_tools or ())
                if _sibling_repo_for_rule(r, dispatch_repo) is not None)


def declared_siblings(agent_tools: "tuple[str, ...] | list[str] | None",
                      dispatch_repo: str | None) -> tuple[str, ...]:
    """The distinct sibling repo names `agent_tools`'s matching rules declare,
    sorted — what a dispatch must place readably at `<repo>` (`worktrees.
    ensure_sibling_worktree`) before granting `sibling_rules`'s own strings."""
    repos = {_sibling_repo_for_rule(r, dispatch_repo) for r in (agent_tools or ())}
    repos.discard(None)
    return tuple(sorted(repos))
