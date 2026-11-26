"""Every launchd job that reaches a bin/ Python script through the script's OWN
shebang, rather than through a pinned venv interpreter named explicitly in
`ProgramArguments`, needs `/opt/homebrew/bin` ahead of `/usr/bin` in its PATH
(issue_01M82HJ26KZ7NQ2BTQYKZK97XC).

On the machine that runs these jobs, `/usr/bin/python3` is 3.9.6 and `/opt/homebrew/bin/python3` is 3.14;
every bin/ script now needs 3.11+. Most launchd jobs are immune to PATH order
entirely — their `ProgramArguments` names the deploy area's own pinned
`venv/bin/python3` explicitly (platform/decisions/0059 rule 4), so the
script's shebang, and therefore PATH, is never consulted. The jobs below are
the exception: each runs a bash/zsh WRAPPER (`ProgramArguments` is the wrapper
itself, not an interpreter), and that wrapper shells out to one of bin/'s
python3 scripts by the script's own path, so the kernel resolves the
wrapper's PATH to find an interpreter for it. `primary-checkout-autoupdate`
hit exactly this the first time it deployed: launchd's thin default PATH has
no /opt/homebrew/bin, so the guard it called exited 127 and the pull refused
every hour (ARCH-441 follow-up; see also
tests/test_check_primary_checkouts.py::test_the_autoupdate_plist_carries_the_path_its_check_needs,
which already pinned that one plist before this file existed).

WHY AN EXPLICIT LIST RATHER THAN A PATTERN. Finding "does this wrapper shell
out to a bin/ python3 script" by parsing shell is the fragile kind of
discovery `bin/check-kb-guards`'s own `_REPOS` dict docstring warns against: a
repo (or here, a wrapper) that stops matching must read as a declared
inspection, not silently drop out of the swept set. A new wrapper that shells
out to a bin/ script is added here in the same PR.
"""
from __future__ import annotations

import plistlib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LAUNCHD = REPO / "launchd"

# plist name -> the wrapper bin/ script it runs directly, which in turn
# shebang-execs a changed python3 script by path.
SHEBANG_DEPENDENT_JOBS = {
    "com.convivy.agent-platform-autopull.plist": "agent-platform-autopull",
    "com.convivy.arch129-remeasure.plist": "arch129-remeasure",
    "com.convivy.knowledge-autopull.plist": "knowledge-autopull",
    "com.convivy.primary-checkout-autoupdate.plist": "primary-checkout-autoupdate",
    "com.convivy.weekly-kb-audit.plist": "launch-weekly-kb-audit",
}


def _path_entries(plist: Path) -> list[str]:
    with plist.open("rb") as fh:
        data = plistlib.load(fh)
    path = data.get("EnvironmentVariables", {}).get("PATH", "")
    return path.split(":") if path else []


def _homebrew_ahead_of_usr_bin(parts: list[str]) -> bool:
    if "/opt/homebrew/bin" not in parts:
        return False
    if "/usr/bin" not in parts:
        return True
    return parts.index("/opt/homebrew/bin") < parts.index("/usr/bin")


def test_the_declared_jobs_still_exist_and_still_run_their_wrapper():
    """A renamed or deleted plist, or a wrapper swapped out from under its
    entry, must fail here rather than silently stop being checked."""
    for plist_name, script in SHEBANG_DEPENDENT_JOBS.items():
        plist = LAUNCHD / plist_name
        assert plist.is_file(), f"{plist_name} no longer exists; update SHEBANG_DEPENDENT_JOBS"
        with plist.open("rb") as fh:
            argv = (plistlib.load(fh).get("ProgramArguments") or [])
        assert any(a.endswith(f"/{script}") for a in argv if isinstance(a, str)), (
            f"{plist_name} no longer runs {script}; update SHEBANG_DEPENDENT_JOBS")


def test_every_shebang_dependent_job_prefers_homebrew_python_in_its_path():
    offenders = {}
    for plist_name in SHEBANG_DEPENDENT_JOBS:
        parts = _path_entries(LAUNCHD / plist_name)
        if not _homebrew_ahead_of_usr_bin(parts):
            offenders[plist_name] = ":".join(parts) or "(no PATH set)"
    assert not offenders, (
        "These launchd jobs resolve a changed bin/ script's `#!/usr/bin/env "
        "python3` shebang through PATH, and must put /opt/homebrew/bin ahead "
        f"of /usr/bin (or omit /usr/bin) to avoid landing on 3.9.6: {offenders}"
    )


def test_the_checker_fires_on_a_path_that_would_pick_the_old_system_python():
    """Positive control: proves `_homebrew_ahead_of_usr_bin` actually rejects the
    hazard it exists to catch, rather than passing for any PATH whatsoever."""
    assert not _homebrew_ahead_of_usr_bin(["/usr/bin", "/opt/homebrew/bin"])
    assert not _homebrew_ahead_of_usr_bin(["/usr/local/bin", "/usr/bin", "/bin"])
    assert _homebrew_ahead_of_usr_bin(["/opt/homebrew/bin", "/usr/bin"])
    assert _homebrew_ahead_of_usr_bin(["/opt/homebrew/bin"])
