"""Regression test for the 2026-11-09 bosun-server outage: a redeploy from
main crashed the server at startup with "ModuleNotFoundError: No module
named 'bosun_merge_reconcile'" because install-bosun-server's `git archive`
pathspec was a hand-kept list of five lib/agent-platform/ modules that had
stopped matching bin/bosun-server's real import closure.

Stages a deploy exactly as bin/install-bosun-server does — from THIS repo's
own committed HEAD, a real production tree, never a synthetic fixture — into
a temporary HOME, then imports bin/bosun-server's entry-point module from
the staged lib ALONE: `-I`, and a `sys.path`/PYTHONPATH naming only the
staged lib, never this repository's own lib/agent-platform/. Confirmed by
hand against the installer as it stood at main 37e04c0bb (before this
fix): this same import raised exactly
`ModuleNotFoundError: No module named 'bosun_merge_reconcile'`.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALLER = REPO / "bin" / "install-bosun-server"

# Refuses loudly rather than reaching the host's real launchd — same shape
# and same reasoning as tests/bash/lib.sh's launchctl stub: `gui/$(id -u)`
# addresses the real per-user launchd domain no matter what HOME this test
# sandboxes, so an unstubbed call would bootstrap a real job. The installer
# treats a refusing launchctl as non-fatal.
_LAUNCHCTL_STUB = """#!/bin/sh
case "$1" in
    print) exit 1 ;;
    kickstart|bootout|bootstrap|stop|kill)
        echo "launchctl stub (tests/test_install_bosun_server_closure.py): refusing to $1" >&2
        exit 1 ;;
    *) exit 0 ;;
esac
"""


def _stub_bin_dir(tmp_path: Path, name: str, script: str) -> Path:
    stub_dir = tmp_path / f"stub-{name}"
    stub_dir.mkdir()
    stub = stub_dir / name
    stub.write_text(script)
    stub.chmod(0o755)
    return stub_dir


def test_staged_deploy_imports_the_whole_closure(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    venv_bin = _stub_bin_dir(tmp_path, "python3", "#!/bin/sh\nexit 0\n")
    launchctl_dir = _stub_bin_dir(tmp_path, "launchctl", _LAUNCHCTL_STUB)

    head = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{launchctl_dir}{os.pathsep}{env.get('PATH', '')}"

    install = subprocess.run(
        [str(INSTALLER), f"--repo={REPO}", f"--ref={head}", "--allow-non-main",
         "--skip-venv", f"--venv-bin-dir={venv_bin}",
         "--tls-cert=/etc/bosun/tls/server.crt",
         "--tls-key=/etc/bosun/tls/server.key"],
        env=env, capture_output=True, text=True,
    )
    assert install.returncode == 0, install.stdout + install.stderr

    staged_lib = home / ".local" / "deploy" / "bosun-server" / "lib" / "agent-platform"
    assert staged_lib.is_dir()

    # CQ·726: the whole-library closure scratch copy must not survive a
    # successful install — the disarmed EXIT trap no longer removes it.
    deploy_dir = home / ".local" / "deploy" / "bosun-server"
    assert not Path(f"{deploy_dir}.closure").exists()

    # -I: ignore the user site, the invoking interpreter's own script
    # directory and any inherited PYTHONPATH (this pytest run's own
    # conftest.py puts THIS repo's lib/agent-platform/ on sys.path, and -I
    # is what keeps that out — it also means PYTHONPATH could not do the
    # resolution below even if passed). The sys.path.insert inside the -c
    # string is what puts the staged lib ahead of the stdlib -I already
    # leaves on sys.path — never this repository's own lib/agent-platform/
    # — so a ModuleNotFoundError here can only mean the staged deploy itself
    # is missing a module bin/bosun-server's real import chain needs.
    probe = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); import bosun_registration",
         str(staged_lib)],
        capture_output=True, text=True,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
