"""Which crew opened a pull request, recorded at the moment it does.

Merge-notice plan's S1 (`projects/platform/specs/merge-notice-plan.md`,
convivy/knowledge#1269). A later slice notifies the crew that opened a pull
request once it merges; this module is where that attribution is written
and read back. `write_pr_crew` is called from the two places in
`bin/agentctl` that actually open a pull request: `cmd_pr_open`'s `gh pr
create` and the knowledge-base proposal path's `library.gh(..., "pr",
"create", ...)`. Nothing else in `bin/` or `lib/` does.

ONE PR-CREW RECORD PER PULL REQUEST, WRITTEN ONCE. `O_CREAT | O_EXCL` at the
final path: the first call to open a PR for a given repo/number wins, and a
second call (a round-fix's own `pr-open` against the same already-open PR,
on the refresh path) leaves the first record untouched rather than
overwriting who actually opened it. `~/.local/state/convivy/pr-crews`,
0700, never under `RUNS_ROOT` or a run's own directory — this records an
attribution ABOUT a run, not a run's own output, and it must outlive any
single run's lifetime the way a run's own directory does not promise to.

ONE RUN-CREW RECORD PER RUN, WRITTEN AT SPAWN. `write_run_crew` is called
from `bin/agentctl`'s `_run_session`, before the child process starts, under
the run's own `run_id` — so `pr-open`'s `_pr_open_crew_attribution` can read
it back long after the run finalizes and the active-runs registry entry is
gone. `~/.local/state/convivy/run-crews`, 0700, for the same "outlives the
run" reason as the pr-crews directory above. The plan requires both
directories denied to every dispatched run's own Bash tool (`DENIED_DIRS`,
`lib/agent-platform/run_sandbox.py`) — their shared parent,
`~/.local/state/convivy`, covers both with one entry.
"""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path.home() / ".local" / "state" / "convivy" / "pr-crews"


def _record_path(repo: str, pr: int) -> Path:
    owner, name = repo.split("/", 1)
    return STATE_DIR / f"{owner}__{name}__{pr}.json"


def write_pr_crew(repo: str, pr: int, *, crew: str, run_id: str | None, source: str) -> bool:
    """Create the attribution record for `repo`'s PR number `pr`.

    `crew` is required and non-empty — the caller resolves "no crew" (an
    unregistered, private or walled-off dispatcher) to "write nothing" BEFORE
    calling this, the same way `write_run_crew` below does; this function
    makes no such judgment itself. `source` is `"run_record"` when `crew` came
    from a run's own recorded crew (`read_run_crew`, below), or `"caller_cwd"`
    when it came from `_dispatching_crew()` of the calling process directly.

    Returns `True` when this call created the record, `False` when one
    already existed for this repo/PR — the `O_CREAT | O_EXCL` refusal that
    makes that so is not an error: the record names who opened the PR, and
    that fact does not change on a second call.
    """
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)  # mkdir's mode is a no-op on an already-existing dir
    path = _record_path(repo, pr)
    payload = {
        "repo": repo,
        "pr": pr,
        "crew": crew,
        "run_id": run_id,
        "opened_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
    }
    data = (json.dumps(payload, indent=2) + "\n").encode()
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    try:
        os.fchmod(fd, 0o600)  # the mode above is umask-masked; this corrects it
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def read_pr_crew(repo: str, pr: int) -> dict | None:
    """The record `write_pr_crew` wrote for `repo`'s PR number `pr`, or `None`.

    `None` for a missing record, for one that is not a regular file owned by
    the calling uid at mode 0600 — a record at any other mode or owner was not
    written by this module's own `write_pr_crew`, so it is not trusted — and
    for one that is not valid JSON.
    """
    path = _record_path(repo, pr)
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if stat.S_IMODE(st.st_mode) != 0o600:
        return None
    if st.st_uid != os.getuid():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


RUN_CREW_STATE_DIR = Path.home() / ".local" / "state" / "convivy" / "run-crews"


def _run_crew_path(run_id: str) -> Path:
    return RUN_CREW_STATE_DIR / f"{run_id}.json"


def write_run_crew(run_id: str, crew: str | None) -> bool:
    """Create `run_id`'s run-crews record, holding the crew that dispatched
    it (`_dispatching_crew()`, bin/agentctl).

    `crew=None` (an unregistered, private or walled-off dispatcher — see
    `_dispatching_crew`'s own docstring) writes nothing and returns `False`:
    a run with no recorded crew reads back as absent, identically to one
    this was never called for.

    `O_CREAT | O_EXCL`, same as `write_pr_crew`: the first write for a given
    `run_id` wins. Returns `True` when this call created the record,
    `False` when one already existed or `crew` was falsy.
    """
    if not crew:
        return False
    RUN_CREW_STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(RUN_CREW_STATE_DIR, 0o700)  # mkdir's mode is a no-op on an already-existing dir
    path = _run_crew_path(run_id)
    payload = {
        "run_id": run_id,
        "crew": crew,
        "written_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    data = (json.dumps(payload, indent=2) + "\n").encode()
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    try:
        os.fchmod(fd, 0o600)  # the mode above is umask-masked; this corrects it
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def read_run_crew(run_id: str) -> str | None:
    """The crew `write_run_crew` recorded for `run_id`, or `None`.

    `None` for a missing record, for one that is not a regular file owned by
    the calling uid at mode 0600 — the same trust check `read_pr_crew` applies
    to its own record — and for one that is not valid JSON or carries no
    `crew` field.
    """
    path = _run_crew_path(run_id)
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if stat.S_IMODE(st.st_mode) != 0o600:
        return None
    if st.st_uid != os.getuid():
        return None
    try:
        return json.loads(path.read_text()).get("crew")
    except (OSError, ValueError):
        return None
