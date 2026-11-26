"""lib/agent-platform/pr_crew_record.py — which crew opened a pull request,
and which crew dispatched a run.

Merge-notice plan's S1 (convivy/knowledge#1269). `pr_crew_state_dir`
(tests/conftest.py, autouse) repoints `STATE_DIR` and `RUN_CREW_STATE_DIR`
at tmp directories for every test, including these.
"""
from __future__ import annotations

import os
import stat

import pr_crew_record as PRC
import registry


def test_write_then_read_round_trips():
    created = PRC.write_pr_crew("acme/widget", 42, crew="crew-aurora",
                                run_id="run-aurora", source="caller_cwd")
    assert created is True
    rec = PRC.read_pr_crew("acme/widget", 42)
    assert rec == {
        "repo": "acme/widget", "pr": 42, "crew": "crew-aurora",
        "run_id": "run-aurora", "opened_at": rec["opened_at"], "source": "caller_cwd",
    }


def test_missing_record_reads_none():
    assert PRC.read_pr_crew("acme/widget", 999) is None


def test_second_write_for_the_same_pr_leaves_the_first_record_unchanged():
    first = PRC.write_pr_crew("acme/widget", 7, crew="crew-aurora", run_id=None,
                              source="caller_cwd")
    second = PRC.write_pr_crew("acme/widget", 7, crew="crew-borealis", run_id=None,
                               source="caller_cwd")
    assert first is True
    assert second is False
    assert PRC.read_pr_crew("acme/widget", 7)["crew"] == "crew-aurora"


def test_record_file_and_directory_modes():
    PRC.write_pr_crew("acme/widget", 1, crew="crew-aurora", run_id=None, source="caller_cwd")
    path = PRC._record_path("acme/widget", 1)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(PRC.STATE_DIR.stat().st_mode) == 0o700


def test_reader_refuses_a_record_at_the_wrong_mode():
    PRC.write_pr_crew("acme/widget", 2, crew="crew-aurora", run_id=None, source="caller_cwd")
    path = PRC._record_path("acme/widget", 2)
    os.chmod(path, 0o644)
    assert PRC.read_pr_crew("acme/widget", 2) is None


def test_reader_refuses_a_record_it_does_not_own(monkeypatch):
    """`read_pr_crew` checks the file's owning uid, not just its mode — a
    record some OTHER uid wrote (however it got that mode) is not this
    reader's to trust. Simulated here by lying about the current uid rather
    than by actually writing as another user, which a test has no privilege
    to do."""
    PRC.write_pr_crew("acme/widget", 3, crew="crew-aurora", run_id=None, source="caller_cwd")
    real_getuid = os.getuid()
    monkeypatch.setattr(PRC.os, "getuid", lambda: real_getuid + 1)
    assert PRC.read_pr_crew("acme/widget", 3) is None


# --- run-crew records (which crew dispatched a run) ---------------------------


def test_write_run_crew_then_read_round_trips():
    created = PRC.write_run_crew("run-aurora", "crew-aurora")
    assert created is True
    assert PRC.read_run_crew("run-aurora") == "crew-aurora"


def test_write_run_crew_with_no_crew_writes_nothing():
    created = PRC.write_run_crew("run-no-crew", None)
    assert created is False
    assert PRC.read_run_crew("run-no-crew") is None
    assert not PRC._run_crew_path("run-no-crew").exists()


def test_missing_run_crew_record_reads_none():
    assert PRC.read_run_crew("run-never-recorded") is None


def test_second_write_for_the_same_run_leaves_the_first_record_unchanged():
    first = PRC.write_run_crew("run-borealis", "crew-aurora")
    second = PRC.write_run_crew("run-borealis", "crew-borealis")
    assert first is True
    assert second is False
    assert PRC.read_run_crew("run-borealis") == "crew-aurora"


def test_run_crew_record_file_and_directory_modes():
    PRC.write_run_crew("run-modes", "crew-aurora")
    path = PRC._run_crew_path("run-modes")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(PRC.RUN_CREW_STATE_DIR.stat().st_mode) == 0o700


def test_run_crew_reader_refuses_a_record_at_the_wrong_mode():
    PRC.write_run_crew("run-wrong-mode", "crew-aurora")
    path = PRC._run_crew_path("run-wrong-mode")
    os.chmod(path, 0o644)
    assert PRC.read_run_crew("run-wrong-mode") is None


def test_run_crew_reader_refuses_a_record_it_does_not_own(monkeypatch):
    PRC.write_run_crew("run-wrong-owner", "crew-aurora")
    real_getuid = os.getuid()
    monkeypatch.setattr(PRC.os, "getuid", lambda: real_getuid + 1)
    assert PRC.read_run_crew("run-wrong-owner") is None


def test_run_crew_record_survives_remove_run(runs_root):
    """The whole point of keeping this record OUTSIDE the active-runs
    registry (this module's own docstring): `registry.remove_run` drops the
    active-registry entry at finalize, well before `pr-open` ever asks for a
    completed worker's crew."""
    registry.add_run({
        "run_id": "run-finalized", "agent": "coder", "task": "t",
        "started_at": "2026-05-31T00:00:00Z", "repo": "globex",
        "worktree": "/tmp/wt", "pid": os.getpid(),
        "parent_run": None, "dispatcher_pid": None,
        "dispatcher_pid_started_at": None,
    })
    PRC.write_run_crew("run-finalized", "crew-aurora")
    assert registry.remove_run("run-finalized") is True
    assert registry.get_run("run-finalized") is None
    assert PRC.read_run_crew("run-finalized") == "crew-aurora"
