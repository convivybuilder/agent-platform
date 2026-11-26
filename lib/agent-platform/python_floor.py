"""Re-exec a bin/ script under a Python 3.11+ interpreter rather than refusing
(issue_01M8390PJ3364XER3EV9DF0B8N, substrate ARCH-082's sibling for the
Python interpreter: a scheduled job's PATH can present an older python3
first, exactly as it can present an older bash).

Every bin/ script calls `ensure_floor` before its startup check passes, so
THIS MODULE MUST PARSE AND RUN UNDER PYTHON 3.9: stdlib only, no `match`, no
3.10+ syntax or APIs.
"""
import os
import shutil
import subprocess
import sys

MIN_VERSION = (3, 11)
REEXEC_MARKER = "CONVIVY_PYTHON_REEXEC"

# Fixed absolute paths tried before anything found on PATH, in this order.
_FIXED_CANDIDATES = ("/opt/homebrew/bin/python3", "/usr/local/bin/python3")


def default_candidates():
    """Candidate interpreters in the order the floor is tried against, each
    yielded at most once."""
    seen = set()
    for path in _FIXED_CANDIDATES:
        if path not in seen:
            seen.add(path)
            yield path
    for minor in range(14, 10, -1):
        found = shutil.which("python3.%d" % minor)
        if found and found not in seen:
            seen.add(found)
            yield found
    found = shutil.which("python3")
    if found and found not in seen:
        seen.add(found)
        yield found


def probe_version(candidate, timeout=5):
    """Run `candidate` and read back its own `sys.version_info[:2]`, or
    `None` when it can't be run or doesn't answer in time."""
    try:
        completed = subprocess.run(
            [candidate, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    try:
        major, minor = completed.stdout.decode().strip().split(".")
        return (int(major), int(minor))
    except ValueError:
        return None


def _refusal_message(prog_name, tried):
    current = ".".join(str(part) for part in sys.version_info[:3])
    message = ("%s needs Python 3.11 or later; this is %s at %s"
                % (prog_name, current, sys.executable))
    if tried:
        message += "; tried " + ", ".join(tried)
    return message


def ensure_floor(prog_name, script_path, candidates=None, probe=None,
                  execv=None, environ=None):
    """Re-exec `script_path` with the caller's own argv under the first
    Python 3.11+ interpreter found; refuse with the pre-existing message,
    naming the candidates tried, when none qualifies.

    Returns normally when the running interpreter already meets the floor.
    Never returns otherwise: it either execs a qualifying interpreter or
    calls `sys.exit`.

    `candidates`, `probe`, `execv` and `environ` are injection points for
    tests; production callers pass none of them.
    """
    if environ is None:
        environ = os.environ
    if sys.version_info[:2] >= MIN_VERSION:
        return

    if environ.get(REEXEC_MARKER):
        # Already re-exec'd once and still old: a candidate that misreported
        # its own version would otherwise loop forever.
        sys.exit(_refusal_message(prog_name, []))

    if probe is None:
        probe = probe_version
    if execv is None:
        execv = os.execv

    running = os.path.realpath(sys.executable) if sys.executable else None
    tried = []
    for candidate in (default_candidates() if candidates is None else candidates):
        if running is not None and os.path.realpath(candidate) == running:
            continue
        tried.append(candidate)
        version = probe(candidate)
        if version is not None and version >= MIN_VERSION:
            environ[REEXEC_MARKER] = "1"
            execv(candidate, [candidate, script_path] + list(sys.argv[1:]))
            return
    sys.exit(_refusal_message(prog_name, tried))
