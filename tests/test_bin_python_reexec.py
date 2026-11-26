"""End-to-end proof that a bin/ script re-execs onto a qualifying Python
rather than refusing when the one PATH finds first is older than the floor
(issue_01M8390PJ3364XER3EV9DF0B8N) — this reproduces the regression itself
(agentctl refusing under PATH=/usr/bin:/bin on a machine whose /usr/bin/python3
is 3.9.6) with a controlled fake interpreter, so the outcome does not depend
on what real pythons happen to be installed on the machine running this test
(CI's Linux and macOS images differ in exactly this way).

The fake `python3` placed first on PATH execs the REAL current interpreter
(never a hardcoded path) under a wrapper that fakes `sys.version_info` and
`sys.executable` before running `bin/agentctl` itself via `runpy`, so the OS
process genuinely goes through the shebang/PATH lookup `agentctl` runs
under in production. A second PATH entry, named after the real
interpreter's own true minor version, gives `python_floor`'s candidate scan
a genuinely qualifying interpreter to find, independent of whether this
machine happens to have /opt/homebrew or /usr/local on it.
"""
import os
import stat
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
AGENTCTL = REPO / "bin" / "agentctl"

_FAKE_OLD_PYTHON3 = """#!{real_python}
import runpy
import sys
sys.executable = "/synthetic/old-python3-for-tests"
sys.version_info = (3, 9, 0, "final", 0)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_agentctl_reexecs_onto_a_qualifying_interpreter_found_on_path(tmp_path):
    real_python = os.path.realpath(sys.executable)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    fake_python3 = bin_dir / "python3"
    fake_python3.write_text(_FAKE_OLD_PYTHON3.format(real_python=real_python))
    fake_python3.chmod(fake_python3.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    # Named after the real interpreter's own true minor version, so
    # `python_floor`'s PATH scan finds a genuinely qualifying interpreter
    # without this test depending on /opt/homebrew or /usr/local existing.
    qualifying_name = "python3.%d" % sys.version_info[1]
    (bin_dir / qualifying_name).symlink_to(real_python)

    home = tmp_path / "home"
    home.mkdir()

    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home)}
    proc = subprocess.run([str(AGENTCTL), "--help"], env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    assert "usage: agentctl" in proc.stdout
