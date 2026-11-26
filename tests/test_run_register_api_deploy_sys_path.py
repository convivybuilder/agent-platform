"""run-register-api's deploy-pinned sys.path contract (platform/decisions/0059).

The deploy area at ~/.local/deploy/run-register-api/ is a `git archive` COPY
of bin/run-register-api and its lib/agent-platform/ import closure, installed
so the daemon always serves what main was deployed from, never whatever
branch the primary checkout happens to be on. bin/run-register-api puts its
own deploy copy of lib/agent-platform/ at sys.path[0] before importing
anything (platform/decisions/0059 rule 1's own module docstring). A sibling
module that inserts `~/.local/lib/agent-platform` — the per-file symlink farm
into the primary checkout — AHEAD of that overrides it for every import after
its own, so the daemon ends up loading its siblings from whatever the
checkout is on rather than from its own pinned copy. This is this test's
whole subject.

Run IN A SUBPROCESS, not in-process: this suite's own conftest strips the
farm path from sys.path for exactly this reason (so an in-process import
never resolves from the checkout the test runner happens to sit in), which
would hide the very bug this test exists to catch.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALLER = REPO / "bin" / "install-run-register-api"


def _deploy_file_list() -> list[str]:
    """The exact repo-relative paths `install-run-register-api`'s `git
    archive` deploys, parsed from the installer rather than kept as a second,
    driftable copy of its own list."""
    text = INSTALLER.read_text()
    m = re.search(
        r'git -C "\$REPO" archive "\$SHA" -- \\\n(.*?)\n\s*> "\$ARCHIVE"',
        text, re.S)
    assert m, "could not find the git-archive file list in install-run-register-api"
    paths = re.findall(r'(bin/\S+|lib/agent-platform/\S+\.py)', m.group(1))
    assert paths, "parsed an empty file list from install-run-register-api"
    return paths


def _lib_module_names(paths: list[str]) -> list[str]:
    return [Path(p).stem for p in paths if p.startswith("lib/agent-platform/")]


# registry.py imports `agent_policy` lazily, inside a function, specifically so
# bin/run-register-api's own import does not pull it in (registry.py's own
# comment on that import says so) — the one deploy-closure module that never
# resolves at process start regardless of this bug, so it is excluded from the
# "must have been imported by merely loading the module" set below.
_NEVER_IMPORTED_AT_LOAD = {"agent_policy"}


def _build_deploy_tree(dest: Path, paths: list[str]) -> None:
    """A copy of the installer's file set, laid out exactly as
    ~/.local/deploy/run-register-api/ is (bin/run-register-api beside its own
    lib/agent-platform/)."""
    for rel in paths:
        src = REPO / rel
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _build_decoy_farm(farm: Path, module_names: list[str]) -> None:
    """A stand-in for `~/.local/lib/agent-platform`, the per-file symlink farm
    into the primary checkout. Each file carries the real module's code (so
    importing it from here, if the bug lets that happen, does not itself
    crash on a missing attribute) plus a marker attribute that is not in the
    deploy tree's copy, so a test can tell the two apart without relying on
    `__file__` alone."""
    farm.mkdir(parents=True, exist_ok=True)
    for name in module_names:
        src = REPO / "lib" / "agent-platform" / f"{name}.py"
        text = src.read_text()
        dst = farm / f"{name}.py"
        dst.write_text(text + "\n__loaded_from_synthetic_farm_decoy__ = True\n")


_DRIVER = """\
import importlib.machinery
import importlib.util
import json
import sys

bin_path = sys.argv[1]
names = sys.argv[2:]

loader = importlib.machinery.SourceFileLoader("run_register_api_under_test", bin_path)
spec = importlib.util.spec_from_loader("run_register_api_under_test", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)

result = {}
for name in names:
    m = sys.modules.get(name)
    result[name] = {
        "file": getattr(m, "__file__", None),
        "is_decoy": bool(getattr(m, "__loaded_from_synthetic_farm_decoy__", False)),
    }
print(json.dumps(result))
"""


def _import_under_deploy_tree(deploy: Path, home: Path, module_names: list[str]):
    """Load `deploy`'s bin/run-register-api in a fresh subprocess whose HOME
    is `home`, then report where each closure module actually resolved from.
    `importing` the module only runs its top-level code (its `main()` sits
    behind `if __name__ == "__main__"`, and this loader never names it
    `__main__`), so nothing here opens the real socket."""
    bin_path = deploy / "bin" / "run-register-api"
    proc = subprocess.run(
        [sys.executable, "-c", _DRIVER, str(bin_path), *module_names],
        cwd=str(deploy),
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, (
        f"importing bin/run-register-api from the deploy tree failed:\n"
        f"stdout: {proc.stdout}\nstderr: {proc.stderr}")
    return json.loads(proc.stdout)


def test_deploy_pinned_daemon_imports_its_siblings_from_its_own_deploy_copy(tmp_path):
    """The regression this item describes: with the bug, `session_lifecycle`
    and `tmux_transcript` each put the decoy farm ahead of the deploy tree on
    sys.path at their own import, so every module imported after that point
    (including `session_state`, imported later by bin/run-register-api
    itself) resolves from the farm instead. Fixed, every module in the
    closure resolves from the deploy tree the whole way through."""
    paths = _deploy_file_list()
    module_names = _lib_module_names(paths)
    assert "session_lifecycle" in module_names
    assert "tmux_transcript" in module_names
    assert "session_state" in module_names

    deploy = tmp_path / "deploy" / "run-register-api"
    _build_deploy_tree(deploy, paths)

    home = tmp_path / "home"
    _build_decoy_farm(home / ".local" / "lib" / "agent-platform", module_names)

    resolved = _import_under_deploy_tree(deploy, home, module_names)

    deploy_lib = (deploy / "lib" / "agent-platform").resolve()
    for name in module_names:
        info = resolved.get(name)
        if name in _NEVER_IMPORTED_AT_LOAD:
            continue
        assert info is not None and info["file"], (
            f"{name} was never imported by bin/run-register-api's closure")
        assert not info["is_decoy"], (
            f"{name} resolved from the synthetic farm decoy, not the deploy tree")
        assert Path(info["file"]).resolve().parent == deploy_lib, (
            f"{name} resolved from {info['file']}, not the deploy tree at {deploy_lib}")
