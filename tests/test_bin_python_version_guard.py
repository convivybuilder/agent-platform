"""The 45 bin/ scripts that used to require a literal `python3.11` binary now
name `#!/usr/bin/env python3` and gate on `sys.version_info` instead
(issue_01M82HJ26KZ7NQ2BTQYKZK97XC): Ubuntu 24.04 ships no `python3.11` at all,
so Builder's Ubuntu rehearsal failed on `agentctl kb sync` with exit 127 under
the old shebang. `bin/agentctl` stands in for all 45 here; the guard's shape
is identical in each.

Each script's own gate now calls `python_floor.ensure_floor`
(issue_01M8390PJ3364XER3EV9DF0B8N), which re-execs onto a qualifying
interpreter rather than refusing outright when one can be found — unit-tested
with injected candidates in `tests/test_python_floor.py`, and exercised
end-to-end against a real re-exec in `tests/test_bin_python_reexec.py`. This
file keeps the refusal path itself under test: faking an old version onto the
CURRENT interpreter, never shelling out to a real `/usr/bin/python3` (CI runs
Linux, where that path is a different Python than the 3.9.6 it is on this
Mac, so a hardcoded path would test the wrong version there), and setting the
re-exec marker so the refusal is deterministic regardless of what
interpreters happen to be installed on the machine running this test.
"""
import subprocess
import sys
from pathlib import Path

import python_floor as PF

REPO = Path(__file__).resolve().parents[1]
AGENTCTL = REPO / "bin" / "agentctl"


def test_agentctl_runs_under_the_current_interpreter():
    proc = subprocess.run([sys.executable, str(AGENTCTL), "--help"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "usage: agentctl" in proc.stdout


def test_agentctl_refuses_under_a_faked_python_3_9_already_reexeced():
    code = (
        "import os, sys\n"
        f"os.environ[{PF.REEXEC_MARKER!r}] = '1'\n"
        "sys.version_info = (3, 9, 6, 'final', 0)\n"
        "sys.argv = ['agentctl', '--help']\n"
        f"src = open({str(AGENTCTL)!r}).read()\n"
        f"exec(compile(src, {str(AGENTCTL)!r}, 'exec'), "
        "{'__name__': '__main__', '__file__': " + repr(str(AGENTCTL)) + "})\n"
    )
    proc = subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True)
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    assert "agentctl needs Python 3.11 or later" in proc.stderr
    assert "3.9.6" in proc.stderr
