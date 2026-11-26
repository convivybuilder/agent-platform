"""lib/agent-platform/python_floor.py — the re-exec helper every bin/ script
calls in place of its own `sys.version_info < (3, 11)` refusal
(issue_01M8390PJ3364XER3EV9DF0B8N): a caller whose PATH presents an older
python3 first now gets re-exec'd onto a qualifying interpreter rather than
refused outright.

Most assertions here drive `ensure_floor` with injected `candidates` and
`probe`, and a fake `execv` that records its argv instead of replacing the
process — those never exec for real. `probe_version` itself is what lets a
bad candidate (missing, unexecutable, hanging, non-zero exit, unparseable
output) get skipped rather than crashing the scan, so the cases below call
it for real against small scripts written into `tmp_path`, and one
`ensure_floor` case runs the real `probe_version` end to end.
"""
import stat
import sys

import pytest

import python_floor as PF


def _write_script(tmp_path, name, body, executable=True):
    path = tmp_path / name
    path.write_text(body)
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


@pytest.fixture
def old_version(monkeypatch):
    """Fake the running interpreter as older than the floor, the condition
    every scenario here starts from."""
    monkeypatch.setattr(sys, "version_info", (3, 9, 6, "final", 0))


@pytest.fixture
def recording_execv():
    calls = []

    def fake(path, argv):
        calls.append((path, list(argv)))

    return fake, calls


def _probe_table(table):
    """A fake probe: candidate -> version tuple (or None), by exact lookup."""
    def probe(candidate):
        return table.get(candidate)
    return probe


def test_picks_the_first_qualifying_candidate_in_order(old_version, recording_execv,
                                                        monkeypatch):
    fake_execv, calls = recording_execv
    monkeypatch.setattr(sys, "executable", "/old/python3")
    monkeypatch.setattr(sys, "argv", ["prog", "--flag", "x"])
    probe = _probe_table({
        "/cand/python3.9": (3, 9),
        "/cand/python3.12": (3, 12),
        "/cand/python3.13": (3, 13),
    })
    PF.ensure_floor(
        "prog", "/path/to/prog",
        candidates=["/cand/python3.9", "/cand/python3.12", "/cand/python3.13"],
        probe=probe, execv=fake_execv, environ={},
    )
    assert calls == [("/cand/python3.12", ["/cand/python3.12", "/path/to/prog",
                                          "--flag", "x"])]


def test_skips_the_running_interpreter(old_version, recording_execv, monkeypatch):
    fake_execv, calls = recording_execv
    monkeypatch.setattr(sys, "executable", "/cand/python3.12")
    monkeypatch.setattr(sys, "argv", ["prog"])
    probe = _probe_table({
        "/cand/python3.12": (3, 12),
        "/cand/python3.13": (3, 13),
    })
    PF.ensure_floor(
        "prog", "/path/to/prog",
        candidates=["/cand/python3.12", "/cand/python3.13"],
        probe=probe, execv=fake_execv, environ={},
    )
    assert calls == [("/cand/python3.13", ["/cand/python3.13", "/path/to/prog"])]


def test_refuses_with_the_tried_list_when_none_qualifies(old_version, recording_execv,
                                                          monkeypatch, capsys):
    fake_execv, calls = recording_execv
    monkeypatch.setattr(sys, "executable", "/old/python3")
    monkeypatch.setattr(sys, "argv", ["prog"])
    probe = _probe_table({
        "/cand/python3.9": (3, 9),
        "/cand/missing": None,
    })
    with pytest.raises(SystemExit) as exc:
        PF.ensure_floor(
            "prog", "/path/to/prog",
            candidates=["/cand/python3.9", "/cand/missing"],
            probe=probe, execv=fake_execv, environ={},
        )
    assert calls == []
    message = str(exc.value)
    assert "prog needs Python 3.11 or later; this is 3.9.6 at /old/python3" in message
    assert "tried /cand/python3.9, /cand/missing" in message


def test_marker_set_and_still_old_refuses_without_exec(old_version, recording_execv,
                                                        monkeypatch):
    fake_execv, calls = recording_execv
    monkeypatch.setattr(sys, "executable", "/old/python3")
    monkeypatch.setattr(sys, "argv", ["prog"])
    probe = _probe_table({"/cand/python3.12": (3, 12)})
    with pytest.raises(SystemExit) as exc:
        PF.ensure_floor(
            "prog", "/path/to/prog",
            candidates=["/cand/python3.12"],
            probe=probe, execv=fake_execv,
            environ={PF.REEXEC_MARKER: "1"},
        )
    assert calls == []
    assert "prog needs Python 3.11 or later; this is 3.9.6 at /old/python3" in str(exc.value)


def test_returns_without_acting_when_already_floor_or_above(recording_execv, monkeypatch):
    fake_execv, calls = recording_execv
    monkeypatch.setattr(sys, "version_info", (3, 11, 0, "final", 0))

    def probe(_candidate):
        raise AssertionError("probe must not run when the floor is already met")

    PF.ensure_floor(
        "prog", "/path/to/prog",
        candidates=["/cand/python3.12"],
        probe=probe, execv=fake_execv, environ={},
    )
    assert calls == []


def test_probe_version_returns_none_for_a_missing_path(tmp_path):
    missing = str(tmp_path / "no-such-interpreter")
    assert PF.probe_version(missing) is None


def test_probe_version_returns_none_for_a_non_executable_file(tmp_path):
    not_executable = _write_script(tmp_path, "not-executable", "#!/bin/sh\necho 3.12\n",
                                    executable=False)
    assert PF.probe_version(not_executable) is None


def test_probe_version_returns_none_on_timeout(tmp_path):
    hangs = _write_script(tmp_path, "hangs", "#!/bin/sh\nsleep 5\n")
    assert PF.probe_version(hangs, timeout=0.5) is None


def test_probe_version_returns_none_on_nonzero_exit(tmp_path):
    # Prints a parseable version before exiting non-zero, so the returncode
    # check itself (not the output-parsing fallback) is what this proves.
    fails = _write_script(tmp_path, "fails", "#!/bin/sh\necho 3.12\nexit 1\n")
    assert PF.probe_version(fails) is None


def test_probe_version_returns_none_on_unparseable_output(tmp_path):
    garbage = _write_script(tmp_path, "garbage", "#!/bin/sh\necho not-a-version\n")
    assert PF.probe_version(garbage) is None


def test_probe_version_returns_the_parsed_tuple_for_a_qualifying_script(tmp_path):
    good = _write_script(tmp_path, "good", "#!/bin/sh\necho 3.12\n")
    assert PF.probe_version(good) == (3, 12)


def test_ensure_floor_with_the_real_probe_skips_every_bad_candidate(
        old_version, recording_execv, monkeypatch, tmp_path):
    fake_execv, calls = recording_execv
    monkeypatch.setattr(sys, "executable", "/old/python3")
    monkeypatch.setattr(sys, "argv", ["prog"])

    missing = str(tmp_path / "no-such-interpreter")
    hangs = _write_script(tmp_path, "hangs", "#!/bin/sh\nsleep 5\n")
    garbage = _write_script(tmp_path, "garbage", "#!/bin/sh\necho not-a-version\n")
    good = _write_script(tmp_path, "good", "#!/bin/sh\necho 3.12\n")

    # `tried` (inside `ensure_floor`) only surfaces in the refusal message,
    # which this scenario never reaches since the last candidate qualifies;
    # recording the order `probe` is called in is the same sequence, since
    # `ensure_floor` appends to `tried` immediately before each probe call.
    probed = []

    def probe_with_short_timeout(candidate):
        probed.append(candidate)
        return PF.probe_version(candidate, timeout=0.5)

    PF.ensure_floor(
        "prog", "/path/to/prog",
        candidates=[missing, hangs, garbage, good],
        probe=probe_with_short_timeout, execv=fake_execv, environ={},
    )
    assert probed == [missing, hangs, garbage, good]
    assert calls == [(good, [good, "/path/to/prog"])]
