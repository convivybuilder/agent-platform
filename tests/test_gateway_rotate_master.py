"""`bin/gateway-rotate-master` — rotate the LiteLLM gateway's master key (E17·2).

Same isolation as `test_gateway_mint_keys.py`: the rotate script runs as a
subprocess with HOME and the env/keys files in a temp dir, a stub HTTP server
on loopback stands in for the gateway, and a stub `launchctl` on PATH records
every call instead of touching the real daemon. Nothing here reaches the live
gateway, the real `llm-gateway.env`, or the real `launchctl`. The fake master
key and the fake consumer key are the only secrets in play, and every test
asserts neither reaches stdout or stderr.

The stub gateway answers `/key/list` (the route the script checks the old
and new key against — see bin/gateway-rotate-master's own comment on
ADMIN_PATH for why a 200 there still proves the master key, though the route
itself takes any authenticated key) by re-reading the env file's current
`LITELLM_MASTER_KEY` on every request, so it needs no advance knowledge of
whatever key the script generates. `/v1/models` answers for any key in
`server.consumer_keys`. `server.still_accepts_old`, off by default, makes
`/key/list` also accept the ORIGINAL master key — the one way to drive the
restore-and-restart path without the script having a real bug.

The refusal and dry-run tests never touch the stub gateway or `launchctl` at
all (the base URL they pass is never dialed), so they run even where this
sandbox cannot bind a loopback port.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ROTATE = REPO / "bin" / "gateway-rotate-master"

MASTER = "sk-test-master-" + "m" * 40
CONSUMER_SERVICE = "litellm-agentctl-virtual-key"
CONSUMER_KEY = "sk-test-consumer-" + "c" * 30
UNDIALED_BASE_URL = "http://127.0.0.1:1"


def _env_file(home):
    return home / ".config" / "convivy" / "llm-gateway.env"


def _keys_file(home):
    return home / ".config" / "convivy" / "litellm-keys.json"


def _seed_keys(home, entries):
    _keys_file(home).write_text(json.dumps(entries, indent=2))


@pytest.fixture
def home(tmp_path):
    """A temp HOME holding an env file with the fake master key, mode 0600,
    and unrelated lines on both sides of it — proof that only the
    LITELLM_MASTER_KEY line is ever touched."""
    h = tmp_path / "home"
    conf = h / ".config" / "convivy"
    conf.mkdir(parents=True)
    env = conf / "llm-gateway.env"
    env.write_text(
        "DEEPSEEK_API_KEY=" + "sk-test-deepseek-" + "u" * 20 + "\n"
        f"LITELLM_MASTER_KEY={MASTER}\n"
        "DATABASE_URL='postgresql://litellm@127.0.0.1:5432/litellm'\n"
    )
    os.chmod(env, 0o600)
    return h


def _assert_no_secret_text(stdout, stderr, *secrets):
    for secret in (MASTER, CONSUMER_KEY, *secrets):
        assert secret not in stdout, "a key was printed to stdout"
        assert secret not in stderr, "a key was printed to stderr"


def _assert_no_secret(result, *secrets):
    _assert_no_secret_text(result.stdout, result.stderr, *secrets)


def _rotate_offline(home, base_url=UNDIALED_BASE_URL, dry_run=False, **extra_env):
    """Runs the rotate script with no stub gateway and no launchctl on PATH —
    used for the refusal and dry-run paths, which never dial out or restart
    anything. The env is built from scratch, as `test_gateway_mint_keys.py`'s
    own `_mint` does, so a developer's own LLM_GATEWAY_* settings cannot leak in."""
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), **extra_env}
    argv = [sys.executable, str(ROTATE)]
    if dry_run:
        argv.append("--dry-run")
    else:
        argv += ["--base-url", base_url]
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)


# ---------------------------------------------------------------------------
# Refusal and dry-run paths: no network, no launchctl, runs anywhere.
# ---------------------------------------------------------------------------

def test_refuses_when_the_keys_file_is_missing_and_writes_nothing(home):
    before = _env_file(home).read_text()
    result = _rotate_offline(home)
    assert result.returncode == 1
    assert "does not exist" in result.stderr
    assert "litellm-keys.json" in result.stderr
    assert _env_file(home).read_text() == before
    _assert_no_secret(result)


def test_refuses_when_the_keys_file_is_empty_and_writes_nothing(home):
    _seed_keys(home, {})
    before = _env_file(home).read_text()
    result = _rotate_offline(home)
    assert result.returncode == 1
    assert "holds no consumer key" in result.stderr
    assert _env_file(home).read_text() == before
    _assert_no_secret(result)


def test_refuses_when_no_entry_carries_a_key_field_and_writes_nothing(home):
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl"}})
    before = _env_file(home).read_text()
    result = _rotate_offline(home)
    assert result.returncode == 1
    assert "holds no entry with a key" in result.stderr
    assert _env_file(home).read_text() == before
    _assert_no_secret(result)


def test_refuses_when_an_entry_equals_the_master_key_and_writes_nothing(home):
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": MASTER}})
    before = _env_file(home).read_text()
    result = _rotate_offline(home)
    assert result.returncode == 1
    assert f"entry {CONSUMER_SERVICE}" in result.stderr
    assert _env_file(home).read_text() == before
    _assert_no_secret(result)


def test_refusal_names_the_offending_entry_not_an_unrelated_one(home):
    _seed_keys(home, {
        "litellm-co-virtual-key": {"account": "co", "key": CONSUMER_KEY},
        CONSUMER_SERVICE: {"account": "agentctl", "key": MASTER},
    })
    result = _rotate_offline(home)
    assert result.returncode == 1
    assert CONSUMER_SERVICE in result.stderr
    assert "litellm-co-virtual-key" not in result.stderr
    _assert_no_secret(result)


def test_dry_run_writes_nothing_and_calls_no_launchctl(home):
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before_env = _env_file(home).read_text()
    before_keys = _keys_file(home).read_text()
    # PATH holds no launchctl at all: a dry run that tried to restart anything
    # would fail with "no such file", not a clean exit.
    result = _rotate_offline(home, dry_run=True, PATH="/usr/bin:/bin")
    assert result.returncode == 0, result.stderr
    assert "dry run" in result.stdout
    assert _env_file(home).read_text() == before_env
    assert _keys_file(home).read_text() == before_keys
    _assert_no_secret(result)


def test_dry_run_still_refuses_when_a_consumer_holds_the_master_key(home):
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": MASTER}})
    result = _rotate_offline(home, dry_run=True, PATH="/usr/bin:/bin")
    assert result.returncode == 1
    assert f"entry {CONSUMER_SERVICE}" in result.stderr
    _assert_no_secret(result)


# ---------------------------------------------------------------------------
# Live path: a stub gateway on loopback and a stub launchctl on PATH.
# ---------------------------------------------------------------------------

class _StubGateway(BaseHTTPRequestHandler):
    def _current_master(self):
        try:
            with open(self.server.env_file, encoding="utf-8") as fh:
                for line in fh:
                    name, sep, value = line.strip().partition("=")
                    if sep and name == "LITELLM_MASTER_KEY":
                        return value.strip().strip("\"'")
        except OSError:
            pass
        return None

    def _respond(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None
        self.server.requests.append({"path": self.path, "auth": auth})
        if self.path == "/health/readiness":
            self._respond(200, {"status": "healthy"})
            return
        if self.path == "/key/list":
            current = self._current_master()
            ok = token is not None and (
                token == current
                or (self.server.still_accepts_old and token == self.server.original_master))
        elif self.path == "/v1/models":
            ok = token in self.server.consumer_keys
        else:
            ok = False
        if ok:
            self._respond(200, {"data": []})
        else:
            self.send_response(401)
            self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def gateway(home):
    server = HTTPServer(("127.0.0.1", 0), _StubGateway)
    server.requests = []
    server.env_file = str(_env_file(home))
    server.consumer_keys = {CONSUMER_KEY}
    server.original_master = MASTER
    server.still_accepts_old = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _make_launchctl_stub(tmp_path, log_path, kickstart_exit=0):
    """A directory holding a stub `launchctl` that logs every call to
    `log_path` and answers `print system/<label>` as not loaded, `print
    gui/<uid>/<label>` as loaded (mirroring sbin/model-provider's own
    restart_gateway, which probes system first and falls back to the
    operator's own gui domain), and `kickstart` with `kickstart_exit` (0,
    succeeding, by default)."""
    d = tmp_path / "launchctl-stub"
    d.mkdir()
    script = d / "launchctl"
    script.write_text(
        "#!/bin/bash\n"
        f'printf \'%s\\n\' "$*" >> {str(log_path)!r}\n'
        'case "$1" in\n'
        '  print)\n'
        '    case "$2" in\n'
        '      system/*) exit 1 ;;\n'
        '      gui/*) exit 0 ;;\n'
        '      *) exit 1 ;;\n'
        '    esac\n'
        '    ;;\n'
        f'  kickstart) exit {kickstart_exit} ;;\n'
        '  *) exit 0 ;;\n'
        'esac\n'
    )
    script.chmod(0o755)
    return str(d)


def _rotate(home, gateway, launchctl_dir, **extra_env):
    url = f"http://127.0.0.1:{gateway.server_address[1]}"
    env = {"HOME": str(home), "PATH": f"{launchctl_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
           **extra_env}
    return subprocess.run(
        [sys.executable, str(ROTATE), "--base-url", url],
        env=env, capture_output=True, text=True, timeout=60,
    )


def test_happy_path_rewrites_only_the_master_key_line_and_verifies(home, gateway, tmp_path):
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before_lines = _env_file(home).read_text().splitlines(keepends=True)
    log_path = tmp_path / "launchctl.log"
    launchctl_dir = _make_launchctl_stub(tmp_path, log_path)

    result = _rotate(home, gateway, launchctl_dir)

    assert result.returncode == 0, result.stderr
    after_lines = _env_file(home).read_text().splitlines(keepends=True)
    assert len(after_lines) == len(before_lines), "no line was added or removed"
    for before_line, after_line in zip(before_lines, after_lines):
        if before_line.startswith("LITELLM_MASTER_KEY="):
            assert after_line != before_line, "the master-key line changed"
            assert after_line.startswith("LITELLM_MASTER_KEY=sk-")
        else:
            assert after_line == before_line, "an unrelated line changed"
    assert stat.S_IMODE(os.stat(_env_file(home)).st_mode) == 0o600

    log_text = log_path.read_text()
    assert f"kickstart -k gui/{os.getuid()}/com.convivy.llm-gateway" in log_text

    assert "old key sha256" in result.stdout and "refused" in result.stdout
    assert "new key sha256" in result.stdout and "accepted" in result.stdout
    assert "consumer key sha256" in result.stdout and CONSUMER_SERVICE in result.stdout
    _assert_no_secret(result)


def test_old_key_still_accepted_restores_the_env_file_and_restarts_again(home, gateway, tmp_path):
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before = _env_file(home).read_text()
    gateway.still_accepts_old = True
    log_path = tmp_path / "launchctl.log"
    launchctl_dir = _make_launchctl_stub(tmp_path, log_path)

    result = _rotate(home, gateway, launchctl_dir)

    assert result.returncode != 0
    assert "old key answered" in result.stderr
    assert "restored the previous master key" in result.stderr
    assert _env_file(home).read_text() == before, "the previous env file was restored byte for byte"
    kickstarts = [line for line in log_path.read_text().splitlines() if line.startswith("kickstart")]
    assert len(kickstarts) == 2, "one restart to rotate, one to restore"
    _assert_no_secret(result)


def test_consumer_key_rejected_restores_the_env_file_and_exits_nonzero(home, gateway, tmp_path):
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before = _env_file(home).read_text()
    gateway.consumer_keys = set()  # no key, old or new, authenticates /v1/models
    log_path = tmp_path / "launchctl.log"
    launchctl_dir = _make_launchctl_stub(tmp_path, log_path)

    result = _rotate(home, gateway, launchctl_dir)

    assert result.returncode != 0
    assert "consumer key" in result.stderr
    assert _env_file(home).read_text() == before
    _assert_no_secret(result)


# ---------------------------------------------------------------------------
# Recovery branches: a failed restart, a timed-out restart, a timed-out
# health wait, and a restore whose own write-back fails. The last three run
# the script in-process via `_load_cli` (not as a subprocess) so the test can
# monkeypatch `subprocess.run`/`time.monotonic`/`_write_atomic_text` rather
# than waiting out a real 30s timeout or a real disk failure.
# ---------------------------------------------------------------------------

def test_restart_that_fails_runs_the_restore_path_and_exits_nonzero(home, tmp_path):
    """No stub gateway here: a failed restart raises before the script ever
    dials a base URL, in both the rotate attempt and the restore attempt, so
    `--base-url` is never touched and this needs no loopback listener."""
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before = _env_file(home).read_text()
    log_path = tmp_path / "launchctl.log"
    launchctl_dir = _make_launchctl_stub(tmp_path, log_path, kickstart_exit=1)

    env = {"HOME": str(home), "PATH": f"{launchctl_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    result = subprocess.run(
        [sys.executable, str(ROTATE), "--base-url", UNDIALED_BASE_URL],
        env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode != 0
    assert "launchctl kickstart" in result.stderr
    assert "restart or health check after the restore failed" in result.stderr
    assert _env_file(home).read_text() == before, "the previous env file was restored byte for byte"
    kickstarts = [line for line in log_path.read_text().splitlines() if line.startswith("kickstart")]
    assert len(kickstarts) == 2, "one restart attempt to rotate, one to restore -- both fail"
    _assert_no_secret(result)


def test_restart_that_times_out_runs_the_restore_path_and_exits_nonzero(home, monkeypatch, capsys):
    """Patches the shared `subprocess` module's `run`, not an attribute of
    the loaded script -- `_launchctl` resolves `subprocess` from
    `sys.modules` either way, whether the script imports it at module scope
    or (as it did before this fix) inside the function."""
    from conftest import _load_cli
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before = _env_file(home).read_text()
    mod = _load_cli("gateway-rotate-master")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1] == "print":
            return subprocess.CompletedProcess(cmd, 0 if cmd[2].startswith("gui/") else 1, "", "")
        if cmd[1] == "kickstart":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("HOME", str(home))

    result = mod.main(["--base-url", UNDIALED_BASE_URL])
    out, err = capsys.readouterr()

    assert result == 1
    assert "launchctl kickstart" in err
    assert "restart or health check after the restore failed" in err
    assert _env_file(home).read_text() == before, "the previous env file was restored byte for byte"
    kickstart_calls = [c for c in calls if c[1] == "kickstart"]
    assert len(kickstart_calls) == 2, "one restart attempt to rotate, one to restore -- both time out"
    _assert_no_secret_text(out, err)


def test_health_wait_that_times_out_runs_the_restore_path_and_exits_nonzero(
        home, monkeypatch, tmp_path, capsys):
    from conftest import _load_cli
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before = _env_file(home).read_text()
    log_path = tmp_path / "launchctl.log"
    launchctl_dir = _make_launchctl_stub(tmp_path, log_path)
    mod = _load_cli("gateway-rotate-master")

    # Jumps the clock past any deadline on the very next check, so the
    # timeout fires without the test actually waiting out HEALTH_TIMEOUT.
    clock = {"n": 0}

    def fake_monotonic():
        clock["n"] += 1
        return clock["n"] * 1000.0

    monkeypatch.setattr(mod.time, "monotonic", fake_monotonic)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{launchctl_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")

    result = mod.main(["--base-url", UNDIALED_BASE_URL])
    out, err = capsys.readouterr()

    assert result == 1
    assert "did not answer 200" in err
    assert "restart or health check after the restore failed" in err
    assert _env_file(home).read_text() == before, "the previous env file was restored byte for byte"
    kickstarts = [line for line in log_path.read_text().splitlines() if line.startswith("kickstart")]
    assert len(kickstarts) == 2, "both restarts succeed; health never answers either time"
    _assert_no_secret_text(out, err)


def test_second_env_file_read_oserror_exits_cleanly_and_writes_nothing(
        home, monkeypatch, capsys):
    """main()'s re-read of the env file (after _read_master_key's own open of
    the same path already succeeded) fails independently here, via a stubbed
    `open` that lets the first call through and raises on the second. No
    write has happened yet, so the only contract is a clean exit, not a
    restore."""
    from conftest import _load_cli
    import builtins
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    before = _env_file(home).read_text()
    mod = _load_cli("gateway-rotate-master")
    env_path = str(_env_file(home))
    real_open = builtins.open
    opens_of_env_file = {"n": 0}

    def flaky_open(path, *args, **kwargs):
        if str(path) == env_path:
            opens_of_env_file["n"] += 1
            if opens_of_env_file["n"] == 2:
                raise OSError(13, "Permission denied", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    monkeypatch.setenv("HOME", str(home))

    result = mod.main(["--base-url", UNDIALED_BASE_URL])
    out, err = capsys.readouterr()

    assert result == 1
    assert "Permission denied" in err
    assert env_path in err
    assert opens_of_env_file["n"] == 2, \
        "the first read (_read_master_key) succeeded; the second (the re-read) failed"
    assert _env_file(home).read_text() == before, "nothing was written before the failed re-read"
    _assert_no_secret_text(out, err)


def test_restore_write_back_oserror_exits_nonzero_and_leaves_the_new_key(
        home, monkeypatch, capsys):
    """No stub gateway and no real launchctl: `_restart_gateway`,
    `_wait_for_health` and `_authed_get` are faked directly so this proves
    the write-back failure alone, independent of any loopback listener or
    subprocess. `_authed_get` always answering 200 drives the one failure
    this test needs -- the old key still accepted -- which is what reaches
    the restore path in the first place."""
    from conftest import _load_cli
    _seed_keys(home, {CONSUMER_SERVICE: {"account": "agentctl", "key": CONSUMER_KEY}})
    mod = _load_cli("gateway-rotate-master")

    restart_calls = {"n": 0}

    def fake_restart_gateway():
        restart_calls["n"] += 1
        return f"gui/{os.getuid()}/{mod.GATEWAY_LABEL}"

    real_write = mod._write_atomic_text
    write_calls = {"n": 0}
    written_after_first_write = {}

    def flaky_write(path, content):
        write_calls["n"] += 1
        if write_calls["n"] == 1:
            real_write(path, content)
            written_after_first_write["content"] = _env_file(home).read_text()
            return
        raise OSError(28, "No space left on device", str(path))

    monkeypatch.setattr(mod, "_restart_gateway", fake_restart_gateway)
    monkeypatch.setattr(mod, "_wait_for_health", lambda base_url, **kw: None)
    monkeypatch.setattr(mod, "_authed_get", lambda base_url, path, key, timeout=10: 200)
    monkeypatch.setattr(mod, "_write_atomic_text", flaky_write)
    monkeypatch.setenv("HOME", str(home))

    result = mod.main(["--base-url", UNDIALED_BASE_URL])
    out, err = capsys.readouterr()

    assert result == 1
    assert "restoring the previous master key failed" in err
    assert "still holds the new master key" in err
    assert "last successful restart used the new master key" in err
    assert _env_file(home).read_text() == written_after_first_write["content"], \
        "the write-back failed, so the env file still holds the new key"
    assert restart_calls["n"] == 1, "the restore's write-back failed before it could restart again"
    _assert_no_secret_text(out, err)


# ---------------------------------------------------------------------------
# _gateway_domain: the system and gui/<uid> `launchctl print` probes each
# treat a hang (subprocess.TimeoutExpired) as a miss rather than crashing.
# Called directly, in-process, with `subprocess.run` faked -- no real
# launchctl or loopback listener needed.
# ---------------------------------------------------------------------------

def test_gateway_domain_system_probe_times_out_the_gui_probe_answers(monkeypatch):
    from conftest import _load_cli
    mod = _load_cli("gateway-rotate-master")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1] == "print" and cmd[2].startswith("system/"):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    domain = mod._gateway_domain()

    assert domain == f"gui/{os.getuid()}/{mod.GATEWAY_LABEL}"
    assert calls == [
        ["launchctl", "print", f"system/{mod.GATEWAY_LABEL}"],
        ["launchctl", "print", f"gui/{os.getuid()}/{mod.GATEWAY_LABEL}"],
    ], "the hung system probe was treated as a miss, so the gui probe was still tried"


def test_gateway_domain_both_probes_time_out_refuses_with_no_domain(monkeypatch):
    from conftest import _load_cli
    mod = _load_cli("gateway-rotate-master")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

    monkeypatch.setattr(subprocess, "run", fake_run)

    domain = mod._gateway_domain()

    assert domain is None, "both probes hung; neither counts as a loaded domain"
    assert calls == [
        ["launchctl", "print", f"system/{mod.GATEWAY_LABEL}"],
        ["launchctl", "print", f"gui/{os.getuid()}/{mod.GATEWAY_LABEL}"],
    ], "both probes were attempted despite the first one hanging"
