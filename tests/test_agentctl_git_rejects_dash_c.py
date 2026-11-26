"""`agentctl git -R` takes no `-C` of its own (issue_01M5553Z509YEJ30464TXNWRPX).

`cmd_git`'s parser is `-R/--repo` followed by `git_args` as `argparse.
REMAINDER`. A `-C <dir>` placed right after `-R <repo>` is not folded into
that remainder — argparse parses it as an unrecognized agentctl option and
refuses before any token is minted. `bin/primary-checkout-autoupdate` and
`bin/agent-platform-autopull` both called `agentctl git -R <slug> -C <dir>
...` until a masked run surfaced the resulting "unrecognized arguments: -C";
both now `cd` into the checkout and pass no `-C` to agentctl at all.

This drives the real binary as a subprocess: the refusal happens inside
argparse, before any mint, so it needs no network and no credential — which
is the contract the two callers above now rely on.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

AGENTCTL = Path(__file__).resolve().parents[1] / "bin" / "agentctl"


def test_git_dash_c_is_refused_before_any_mint():
    proc = subprocess.run(
        [sys.executable, str(AGENTCTL), "git", "-R", "example-org/example",
         "-C", "/nonexistent", "status"],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "unrecognized arguments: -C" in proc.stderr, proc.stderr
