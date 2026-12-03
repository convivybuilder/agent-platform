"""lib/agent-platform/model_switch.py and `agentctl switch-model` (E27 slice
1, CQ·764): one function answers whether a model can be switched to, and one
record of each switch.

`model_switch.py` did not exist before this slice, so every test below that
exercises `model_switch.refusal`/`model_switch.record` failed at collection
with `ModuleNotFoundError: No module named 'model_switch'` before this slice
— confirmed by moving `lib/agent-platform/model_switch.py` aside and running
this file (see the commit message / PR body for the exact command). The CLI
tests (`cmd_switch_model`) failed with `AttributeError: module 'agentctl'
has no attribute 'cmd_switch_model'` against a copy of `bin/agentctl` saved
before this slice's edits, confirmed the same way.
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time

import model_switch as MS


# --- refusal(): the four shared conditions, with synthetic model names -----

def _unreached(*_a, **_kw):
    raise AssertionError("this check must not run once an earlier condition refused")


def test_unknown_model_names_does_not_exist():
    refusal = MS.refusal(
        "synthetic-unknown-model",
        model_known=lambda m: False,
        is_gateway_model=_unreached,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
    )
    assert refusal is not None
    condition, message = refusal
    assert condition == "does-not-exist"
    assert "synthetic-unknown-model" in message
    assert "does not serve" in message


def test_gateway_model_with_no_key_names_no_credential():
    class _NoKey(Exception):
        pass

    def _raise_no_key():
        raise _NoKey("no key for test")

    refusal = MS.refusal(
        "widgetware/widget-flash",
        model_known=lambda m: True,
        is_gateway_model=lambda m: True,
        provider_refusal_for=lambda m: None,
        gateway_virtual_key=_raise_no_key,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
        credential_error=_NoKey,
    )
    assert refusal == ("no-credential", "no credential covers it")


def test_disabled_provider_names_provider_disabled():
    refusal = MS.refusal(
        "widgetware/widget-flash",
        model_known=lambda m: True,
        is_gateway_model=lambda m: True,
        provider_refusal_for=lambda m: "model widgetware is served by provider "
                                       "widgetware, which this install has not enabled",
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
    )
    assert refusal == ("provider-disabled",
                       "model widgetware is served by provider widgetware, "
                       "which this install has not enabled")


def test_unreachable_gateway_names_lane_unreachable():
    refusal = MS.refusal(
        "widgetware/widget-flash",
        model_known=lambda m: True,
        is_gateway_model=lambda m: True,
        provider_refusal_for=lambda m: None,
        gateway_virtual_key=lambda: "vk-test",
        gateway_reachable=lambda: False,
        gateway_url=lambda: "http://127.0.0.1:4000",
    )
    assert refusal == ("lane-unreachable", "its provider (http://127.0.0.1:4000) is unreachable")


def test_known_gateway_model_with_everything_ok_permits():
    refusal = MS.refusal(
        "widgetware/widget-flash",
        model_known=lambda m: True,
        is_gateway_model=lambda m: True,
        provider_refusal_for=lambda m: None,
        gateway_virtual_key=lambda: "vk-test",
        gateway_reachable=lambda: True,
        gateway_url=_unreached,
    )
    assert refusal is None


def test_claude_direct_known_model_permits_without_gateway_checks():
    """A non-gateway model never reads the provider/credential/reachability
    checks at all — the same perf property `_spawn_override_preflight` had
    before this moved."""
    refusal = MS.refusal(
        "claude-opus-5",
        model_known=lambda m: True,
        is_gateway_model=lambda m: False,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
    )
    assert refusal is None


def test_codex_branch_skipped_when_not_supplied():
    """`_spawn_override_preflight` passes neither `is_codex_model` nor
    `codex_dispatch_refusal` — a known, non-gateway model permits with no
    Codex check running at all, matching dispatch's own prior behaviour
    (Codex is gated later, separately, in `cmd_spawn`)."""
    refusal = MS.refusal(
        "gpt-5.6-terra",
        model_known=lambda m: True,
        is_gateway_model=lambda m: False,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
    )
    assert refusal is None


def test_codex_dispatch_refusal_names_provider_disabled():
    refusal = MS.refusal(
        "gpt-5.6-terra",
        model_known=lambda m: True,
        is_gateway_model=lambda m: False,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
        is_codex_model=lambda m: True,
        codex_dispatch_refusal=lambda m: "the PreToolUse guards do not bind this run: synthetic",
    )
    assert refusal == ("provider-disabled",
                       "the PreToolUse guards do not bind this run: synthetic")


def test_codex_with_login_status_failing_names_no_credential(monkeypatch):
    """`codex login status` exiting non-zero is `no-credential` — the binary
    is stubbed via a fake `subprocess.run`, never Codex's own auth file."""
    class _FakeCompleted:
        returncode = 1

    def _fake_run(argv, **kw):
        assert argv == ["codex", "login", "status"]
        return _FakeCompleted()

    monkeypatch.setattr(MS.subprocess, "run", _fake_run)

    refusal = MS.refusal(
        "gpt-5.6-terra",
        model_known=lambda m: True,
        is_gateway_model=lambda m: False,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
        is_codex_model=lambda m: True,
        codex_dispatch_refusal=lambda m: None,
    )
    assert refusal == ("no-credential",
                       "codex login status exited non-zero; no Codex credential is active")


def test_codex_with_login_status_passing_permits(monkeypatch):
    class _FakeCompleted:
        returncode = 0

    monkeypatch.setattr(MS.subprocess, "run", lambda argv, **kw: _FakeCompleted())

    refusal = MS.refusal(
        "gpt-5.6-terra",
        model_known=lambda m: True,
        is_gateway_model=lambda m: False,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
        is_codex_model=lambda m: True,
        codex_dispatch_refusal=lambda m: None,
    )
    assert refusal is None


def _stub_codex_sleeper(tmp_path, seconds):
    """A `codex` on PATH whose `login status` sleeps past any timeout under
    test, so a caller that returns promptly proved the timeout fired rather
    than the subprocess finishing on its own."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "codex"
    stub.write_text(f"#!/bin/sh\nsleep {seconds}\nexit 0\n")
    stub.chmod(0o755)
    return bindir


def test_codex_login_status_timeout_names_no_credential_within_the_timeout(
        tmp_path, monkeypatch):
    """A `codex login status` that hangs must not hang `switch-model` with it —
    confirmed against the pre-fix code by running this same stub/timeout setup
    against `_codex_logged_in` restored from `git show 697922adb` (see the PR
    body), where it ran with no `timeout` kwarg at all and so blocked for the
    stub's full sleep instead of returning early."""
    bindir = _stub_codex_sleeper(tmp_path, seconds=5)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(MS, "_CODEX_LOGIN_STATUS_TIMEOUT_S", 0.3)

    started = time.monotonic()
    refusal = MS.refusal(
        "gpt-5.6-terra",
        model_known=lambda m: True,
        is_gateway_model=lambda m: False,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
        is_codex_model=lambda m: True,
        codex_dispatch_refusal=lambda m: None,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 4, "returned after the stub's 5s sleep — the timeout did not fire"
    assert refusal == ("no-credential",
                       "codex login status timed out; no Codex credential is active")


def test_codex_missing_binary_names_no_credential(monkeypatch):
    """A missing `codex` executable is `no-credential`, named as a missing
    binary rather than the generic non-zero-exit message."""
    def _raise_not_found(argv, **kw):
        raise FileNotFoundError("no such file: codex")
    monkeypatch.setattr(MS.subprocess, "run", _raise_not_found)

    refusal = MS.refusal(
        "gpt-5.6-terra",
        model_known=lambda m: True,
        is_gateway_model=lambda m: False,
        provider_refusal_for=_unreached,
        gateway_virtual_key=_unreached,
        gateway_reachable=_unreached,
        gateway_url=_unreached,
        is_codex_model=lambda m: True,
        codex_dispatch_refusal=lambda m: None,
    )
    assert refusal == ("no-credential",
                       "codex is not on PATH; no Codex credential is active")


# --- record() ---------------------------------------------------------------

def test_record_carries_every_field(tmp_path):
    entry = MS.record(
        target="run",
        id="run-synthetic01",
        from_model="claude-sonnet-5",
        to_model="widgetware/widget-flash",
        reason="testing the switch record",
        is_gateway_model=lambda m: m == "widgetware/widget-flash",
        is_codex_model=lambda m: False,
        runs_root=tmp_path,
    )
    assert entry["target"] == "run"
    assert entry["id"] == "run-synthetic01"
    assert entry["from"] == "claude-sonnet-5"
    assert entry["to"] == "widgetware/widget-flash"
    assert entry["from_lane"] == "subscription"
    assert entry["to_lane"] == "gateway"
    assert entry["reason"] == "testing the switch record"
    assert entry["at"]

    log_path = tmp_path / MS.MODEL_SWITCHES_LOG_NAME
    lines = log_path.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == entry


def test_record_appends_to_run_meta_model_history(tmp_path):
    import telemetry as T

    run_dir = T.create_run_dir("run-synthetic02", date="2026-11-28", root=tmp_path)
    T.write_meta(run_dir, run_id="run-synthetic02", agent="coder", task="t",
                started_at=T.now_iso(), repo="agent-platform", worktree=str(tmp_path),
                profile="p", model="claude-sonnet-5")

    entry = MS.record(
        target="run",
        id="run-synthetic02",
        from_model="claude-sonnet-5",
        to_model="gpt-5.6-terra",
        reason="testing model_history",
        is_gateway_model=lambda m: False,
        is_codex_model=lambda m: m == "gpt-5.6-terra",
        runs_root=tmp_path,
        run_meta_dir=run_dir,
    )
    meta = T.read_meta(run_dir)
    assert meta["model_history"] == [entry]


def test_record_concurrent_calls_do_not_drop_a_model_history_entry(tmp_path, monkeypatch):
    """Two `record` calls on one run — two `switch-model` invocations, or one
    racing the dispatcher's own meta.json writes — must both land in
    `model_history`. Forces the interleave with a monkeypatched `json.loads`
    that pauses the first caller right after it reads meta.json; the second
    caller is released to run fully during that pause. Before round 3's fix,
    `record` read meta.json and built its `model_history` list OUTSIDE
    `update_meta`'s lock, so the first caller's write — built from the `cur`
    it read before the second caller wrote — clobbered the second caller's
    entry: this test fails against 7c0b79388, where `record` still read via
    `T.read_meta` ahead of the lock (confirmed by running it against a copy
    of model_switch.py saved at that commit, restored afterward rather than
    checked out). With the read, append and write all inside the one lock,
    the second caller's own read-modify-write cannot start until the first
    one's lock is released, so both entries survive."""
    import telemetry as T

    run_dir = T.create_run_dir("run-synthetic03", date="2026-11-28", root=tmp_path)
    T.write_meta(run_dir, run_id="run-synthetic03", agent="coder", task="t",
                started_at=T.now_iso(), repo="agent-platform", worktree=str(tmp_path),
                profile="p", model="claude-sonnet-5")

    orig_loads = json.loads
    paused = threading.Event()

    def paced_loads(s, *a, **k):
        result = orig_loads(s, *a, **k)
        if isinstance(result, dict) and "run_id" in result and not paused.is_set():
            paused.set()
            time.sleep(0.3)
        return result

    monkeypatch.setattr(T.json, "loads", paced_loads)

    def _record(reason):
        return MS.record(
            target="run",
            id="run-synthetic03",
            from_model="claude-sonnet-5",
            to_model="gpt-5.6-terra",
            reason=reason,
            is_gateway_model=lambda m: False,
            is_codex_model=lambda m: m == "gpt-5.6-terra",
            runs_root=tmp_path,
            run_meta_dir=run_dir,
        )

    entries = {}

    def writer_a():
        entries["a"] = _record("first switch")

    def writer_b():
        assert paused.wait(timeout=5), "writer_a never reached its paused read"
        entries["b"] = _record("second switch")

    t_a = threading.Thread(target=writer_a)
    t_b = threading.Thread(target=writer_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=5)
    t_b.join(timeout=5)
    assert not t_a.is_alive() and not t_b.is_alive(), "a writer did not finish in time"

    meta = T.read_meta(run_dir)
    assert meta["model_history"] == [entries["a"], entries["b"]]


def test_record_for_a_session_does_not_touch_any_run_meta(tmp_path):
    """`target == "session"` never writes `model_history` anywhere — there is
    no run directory to write it into."""
    entry = MS.record(
        target="session",
        id="session-synthetic01",
        from_model="claude-sonnet-5",
        to_model="claude-opus-5",
        reason="testing a co-session switch record",
        is_gateway_model=lambda m: False,
        is_codex_model=lambda m: False,
        runs_root=tmp_path,
    )
    assert entry["target"] == "session"
    assert entry["from_lane"] == entry["to_lane"] == "subscription"


# --- `agentctl switch-model` --------------------------------------------

def _seed_run_dir_for_switch(agentctl, tmp_path, monkeypatch, run_id, *, model):
    import telemetry as T
    monkeypatch.setattr(agentctl, "RUNS_ROOT", tmp_path)
    monkeypatch.setattr(T, "RUNS_ROOT", tmp_path)
    d = T.create_run_dir(run_id, date="2026-11-28")
    T.write_meta(d, run_id=run_id, agent="coder", task="t",
                started_at=T.now_iso(), repo="agent-platform", worktree=str(tmp_path),
                profile="p", model=model)
    return d


def _switch_model_args(*, run_id, model, reason):
    return argparse.Namespace(run_id=run_id, model=model, reason=reason)


def test_cmd_switch_model_refuses_a_blank_reason(agentctl, capsys):
    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-does-not-matter", model="sonnet", reason="   "))
    assert rc == 2
    assert "--reason" in capsys.readouterr().err


def test_cmd_switch_model_refuses_a_missing_reason(agentctl, capsys):
    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-does-not-matter", model="sonnet", reason=None))
    assert rc == 2
    assert "--reason" in capsys.readouterr().err


def test_cmd_switch_model_refuses_an_unknown_model(agentctl, capsys):
    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-does-not-matter",
                           model="synthetic-unknown-model", reason="testing"))
    assert rc == 2
    err = capsys.readouterr().err
    assert "does-not-exist" in err
    assert "does not serve" in err


def test_cmd_switch_model_refuses_an_unknown_run_id(agentctl, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agentctl, "RUNS_ROOT", tmp_path)
    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-nonexistent", model="sonnet", reason="testing"))
    assert rc == 1
    assert "no run dir" in capsys.readouterr().err


def test_cmd_switch_model_accepted_records_and_writes_request_file(
        agentctl, tmp_path, monkeypatch):
    import telemetry as T
    run_dir = _seed_run_dir_for_switch(agentctl, tmp_path, monkeypatch,
                                       "run-switch-ok", model="claude-sonnet-5")
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)

    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-switch-ok", model="opus", reason="trying opus"))
    assert rc == 0

    meta = T.read_meta(run_dir)
    assert len(meta["model_history"]) == 1
    entry = meta["model_history"][0]
    assert entry["from"] == "claude-sonnet-5"
    assert entry["to"] == agentctl.model_id("opus")
    assert entry["reason"] == "trying opus"

    request = json.loads((run_dir / "switch-request.json").read_text())
    assert request == entry

    log_lines = (tmp_path / MS.MODEL_SWITCHES_LOG_NAME).read_text().splitlines()
    assert len(log_lines) == 1
    assert json.loads(log_lines[0]) == entry


def test_cmd_switch_model_refuses_an_already_ended_run(agentctl, tmp_path, monkeypatch, capsys):
    """`_resolve_run_dir_for_diagnostic` deliberately finds a historical run too —
    confirmed against the pre-fix code by restoring `bin/agentctl` from
    `git show 697922adb` (see the PR body), where this same ended run was
    accepted: it recorded a switch and wrote `switch-request.json` for a run
    nothing will ever read it from."""
    import telemetry as T
    run_dir = _seed_run_dir_for_switch(agentctl, tmp_path, monkeypatch,
                                       "run-switch-ended", model="claude-sonnet-5")
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)
    T.update_meta(run_dir, ended_at="2026-11-28T00:00:00Z")

    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-switch-ended", model="opus", reason="trying opus"))
    assert rc == 2
    err = capsys.readouterr().err
    assert "run-switch-ended" in err
    assert "ended" in err

    meta = T.read_meta(run_dir)
    assert "model_history" not in meta
    assert not (run_dir / "switch-request.json").exists()
    assert not (tmp_path / MS.MODEL_SWITCHES_LOG_NAME).exists()


def _race_at_record_entry(agentctl, monkeypatch, *, race_fn):
    """Make the race land exactly as `cmd_switch_model` calls `MS.record`
    (the module `agentctl` itself holds a reference to): on the pre-round-4
    code, `from_model=meta.get(...)` and the `ended_at` refusal are both
    already evaluated from `cmd_switch_model`'s own earlier unlocked
    `T.read_meta` snapshot by the time Python reaches this call, so a race
    landing here reproduces the gap exactly — the stale snapshot is already
    baked into the call's arguments (`from_model`) or has already been
    acted on (the `ended_at` check, evaluated before this call). On the
    fixed code, this is before `record`'s own locked read, so the race is
    visible to it. Patching the call itself, rather than threading a real
    concurrent writer, pins the race to land in that window deterministically
    regardless of which code is under test."""
    orig_record = agentctl.MS.record

    def _record_after_race(*args, **kwargs):
        race_fn()
        return orig_record(*args, **kwargs)

    monkeypatch.setattr(agentctl.MS, "record", _record_after_race)


def test_cmd_switch_model_records_the_model_live_at_switch_time_not_a_stale_read(
        agentctl, tmp_path, monkeypatch):
    """A dispatcher-style `update_meta` call rewriting `model` (the ARCH-131
    fail-over, landing while the run is live) in the gap `_race_at_record_entry`
    forces must not leave the switch record naming a stale model: it must
    name the model actually in meta.json at the moment of the switch. Fails
    against 682ca6f25, where `cmd_switch_model` had already read `from_model`
    off its own unlocked `T.read_meta` snapshot — taken before this race —
    and passed it into `MS.record` as a plain argument, so it recorded the
    pre-race model instead — confirmed by running this test against that
    commit before this round's fix (see the PR body for the exact
    command)."""
    import telemetry as T
    run_dir = _seed_run_dir_for_switch(agentctl, tmp_path, monkeypatch,
                                       "run-switch-race", model="claude-sonnet-5")
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)
    _race_at_record_entry(
        agentctl, monkeypatch,
        race_fn=lambda: T.update_meta(run_dir, model="claude-opus-5"))

    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-switch-race", model="opus", reason="trying opus"))
    assert rc == 0

    meta = T.read_meta(run_dir)
    assert len(meta["model_history"]) == 1
    entry = meta["model_history"][0]
    assert entry["from"] == "claude-opus-5"
    assert entry["from"] != "claude-sonnet-5"

    request = json.loads((run_dir / "switch-request.json").read_text())
    assert request == entry
    log_lines = (tmp_path / MS.MODEL_SWITCHES_LOG_NAME).read_text().splitlines()
    assert len(log_lines) == 1
    assert json.loads(log_lines[0]) == entry


def test_cmd_switch_model_refuses_when_run_ends_in_the_same_race_window(
        agentctl, tmp_path, monkeypatch, capsys):
    """A run that ends in the gap `_race_at_record_entry` forces must still
    be refused, not recorded against the model it had before it ended.
    Fails against 682ca6f25, where `cmd_switch_model` had already checked
    `ended_at` against its own unlocked `T.read_meta` snapshot — taken
    before this race — and found the run still live, so it went on to
    record a switch against it — confirmed by running this test against
    that commit before this round's fix (see the PR body for the exact
    command)."""
    import telemetry as T
    run_dir = _seed_run_dir_for_switch(agentctl, tmp_path, monkeypatch,
                                       "run-switch-ends-midrace", model="claude-sonnet-5")
    monkeypatch.setattr(agentctl, "_model_override_refusal", lambda parent: None)
    _race_at_record_entry(
        agentctl, monkeypatch,
        race_fn=lambda: T.update_meta(run_dir, ended_at="2026-11-29T00:00:00Z"))

    rc = agentctl.cmd_switch_model(
        _switch_model_args(run_id="run-switch-ends-midrace", model="opus", reason="trying opus"))
    assert rc == 2
    err = capsys.readouterr().err
    assert "run-switch-ends-midrace" in err
    assert "ended" in err

    meta = T.read_meta(run_dir)
    assert "model_history" not in meta
    assert not (run_dir / "switch-request.json").exists()
    assert not (tmp_path / MS.MODEL_SWITCHES_LOG_NAME).exists()


# --- regression: `_spawn_override_preflight`'s four conditions, unchanged --

def test_spawn_override_preflight_four_conditions_unchanged_from_base(
        agentctl, monkeypatch, tmp_path):
    """Pins the exact refusal text `_spawn_override_preflight` produced for
    each of its four conditions before this slice moved their ordering into
    `model_switch.refusal` — confirmed unchanged by running this same
    assertion set against a copy of `bin/agentctl` saved before this slice's
    edits (see the commit message / PR body)."""
    # Condition 1: unknown model.
    refusal = agentctl._spawn_override_preflight(model="claude-not-a-real-model", parent=None)
    assert refusal == (
        "resolves to 'claude-not-a-real-model', which this platform does not serve"
    )

    # Condition 2: disabled provider (before the credential/reachability checks).
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", tmp_path / "does-not-exist")

    def _unreached_cred(*a, **kw):
        raise AssertionError("must not run once the provider gate refused")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", _unreached_cred)
    monkeypatch.setattr(agentctl, "_gateway_reachable", _unreached_cred)
    refusal = agentctl._spawn_override_preflight(model="deepseek/deepseek-flash", parent=None)
    assert refusal == (
        "model deepseek is served by provider deepseek, which this install "
        "has not enabled. The operator enables it with: "
        "sudo /opt/builder/libexec/model-provider enable deepseek"
    )

    # Condition 3: no gateway credential.
    record = tmp_path / "model-providers"
    record.write_text("deepseek\ttest-operator\t2026-11-10T00:00:00Z\n")
    monkeypatch.setattr(agentctl.MP, "_RECORD_PATH", record)

    class _NoKey(agentctl.SpawnPreflightError):
        pass
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", lambda: (_ for _ in ()).throw(_NoKey("x")))
    refusal = agentctl._spawn_override_preflight(model="deepseek/deepseek-flash", parent=None)
    assert refusal == "no credential covers it"

    # Condition 4: gateway unreachable.
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", lambda: "vk-test")
    monkeypatch.setattr(agentctl, "_gateway_reachable", lambda **kw: False)
    monkeypatch.setattr(agentctl, "_gateway_url", lambda: "http://127.0.0.1:4000")
    refusal = agentctl._spawn_override_preflight(model="deepseek/deepseek-flash", parent=None)
    assert refusal == "its provider (http://127.0.0.1:4000) is unreachable"
