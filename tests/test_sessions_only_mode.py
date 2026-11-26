"""bin/sessions-only-mode — the CLI wrapper install.sh reads SESSIONS_ONLY
through (E12·2 S6; platform/decisions/0092).

**The wrapper must parse only the file it is given, never the calling
account's own file too** (reviewers, PR #1267 round 1). Before this fix the
wrapper imported `vault_plane`, and that import evaluates
`vault_plane.SESSIONS_ONLY` from the calling account's own
`session-agent.env` at module level — before the wrapper's own `--config`
was even parsed, and regardless of what it named. A malformed value in that
file crashed every `install.sh` run, including one that named a different,
well-formed file via `--config`.

Run in a subprocess with `builder_root.CONFIG` patched to a synthetic file
standing in for "the calling account's own session-agent.env", so this never
reads or writes anything under a real account's `~/.config/convivy/`.
"""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WRAPPER = REPO / "bin" / "sessions-only-mode"
LIB = REPO / "lib" / "agent-platform"


def _run_isolated(tmp_path, accounts_own_file_text, *, config=None):
    """Run bin/sessions-only-mode with `builder_root.CONFIG` (the calling
    account's own file) pre-loaded with `accounts_own_file_text`, and
    `--config config` passed on the command line when `config` is given.
    """
    accounts_own_file = tmp_path / "account-home" / "session-agent.env"
    accounts_own_file.parent.mkdir(parents=True)
    accounts_own_file.write_text(accounts_own_file_text)

    argv = [str(WRAPPER)]
    if config is not None:
        argv += ["--config", str(config)]

    # builder_root.CONFIG is patched AFTER builder_root is imported but
    # BEFORE the wrapper runs, so the wrapper's own read of the file it was
    # given (or, with no --config, of builder_root.CONFIG itself) is the
    # only read that happens — never a module-level read on top of it.
    script = f"""
import runpy
import sys
sys.path.insert(0, {str(LIB)!r})
import builder_root
from pathlib import Path
builder_root.CONFIG = Path({str(accounts_own_file)!r})
sys.argv = {argv!r}
runpy.run_path({str(WRAPPER)!r}, run_name="__main__")
"""
    return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)


def test_a_malformed_value_in_the_accounts_own_file_does_not_affect_an_explicit_config(tmp_path):
    """FAILS AGAINST 510cbcbdf: that commit's wrapper imports `vault_plane`,
    whose module-level `SESSIONS_ONLY = _sessions_only_from_config()` reads
    `builder_root.CONFIG` (here, the malformed account file) regardless of
    `--config`, so the import itself raises before `--config` is read at all.
    """
    good_config = tmp_path / "passed" / "session-agent.env"
    good_config.parent.mkdir(parents=True)
    good_config.write_text("SESSIONS_ONLY=1\n")

    out = _run_isolated(tmp_path, "SESSIONS_ONLY=banana\n", config=good_config)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "1\n"


def test_an_unconfigured_accounts_own_file_still_refuses(tmp_path):
    """With no --config, the wrapper reads the account's own file, same as
    always — the isolation above must not turn the refusal off entirely."""
    out = _run_isolated(tmp_path, "SESSIONS_ONLY=banana\n")
    assert out.returncode == 1
    assert "SESSIONS_ONLY" in out.stderr
    assert "banana" in out.stderr
