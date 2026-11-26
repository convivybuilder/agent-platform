"""agent-activity-report records its session activity in the Archives (E39, CQ·640).

Two kinds, one per run: `activity-outcomes` and `activity-sessions-summary` (every
session, worker trees stripped), plus `activity-session-tree` once per session whose
worker tree changed since the last run that posted it successfully — the local record
`TREE_RECORD_DEFAULT` tracks what was last posted, so an unchanged tree, a failed post,
or a tree cut short by the per-run deadline is never mistaken for "already current".
"""
from __future__ import annotations

import json

import pytest


class _CreatedResp:
    status = 201
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _stub_corpus(aar, monkeypatch, outcomes=None, sessions=None):
    monkeypatch.setattr(aar.cj, "outcomes_for_days", lambda days: outcomes or [])
    monkeypatch.setattr(aar.cj, "sessions_for_days", lambda days: sessions or [])


def _point_at_tmp(aar, monkeypatch, tmp_path):
    """Every on-disk path `main()` writes, redirected under `tmp_path` — no test
    may reach the real agent-runs tree or the real Archives."""
    monkeypatch.setattr(aar, "OUT_DEFAULT", tmp_path / "sessions.json")
    monkeypatch.setattr(aar, "OUTCOMES_DEFAULT", tmp_path / "outcomes.json")
    monkeypatch.setattr(aar, "TREE_RECORD_DEFAULT", tmp_path / "tree_hashes.json")


def _capture_post_report_snapshot(monkeypatch, aar, results=None):
    """Stub `signal_client.post_report_snapshot`, capturing every call's
    kind/job/text/generated_at/dedup_key/meta without reaching the network.
    `results`, keyed by kind, overrides the default 'created' return — a test
    simulating a failed tree post passes `{'activity-session-tree': 'error:503'}`."""
    calls = []
    results = results or {}

    def fake(kind, job, text, generated_at, *, dedup_key=None, meta=None,
            deadline=None, tok=None):
        calls.append({"kind": kind, "job": job, "text": text,
                      "generated_at": generated_at, "dedup_key": dedup_key,
                      "meta": meta})
        return results.get(kind, "created")

    monkeypatch.setattr(aar.signal_client, "post_report_snapshot", fake)
    return calls


def _session_with_tree(session_id: str, *, usd: float = 1.0, task: str = "x") -> dict:
    """A synthetic `cj.sessions_for_days` row with one worker node. `finch` is
    an unregistered product under the suite's default synthetic registry, so
    its task/label redact — these tests only need the tree's identity to
    change, which `usd` (kept by `_trim_node` regardless of redaction) does
    without depending on registry posture."""
    return {
        "session_id": session_id, "kind": "agentctl", "product": "finch",
        "agent": "coder", "label": "l", "task": "t", "total_usd": usd, "worker_count": 1,
        "nodes": [{"product": "finch", "agent": "coder", "task": task, "label": "y", "usd": usd}],
    }


def test_write_mode_posts_the_outcomes_report_to_the_archives(
        agent_activity_report, monkeypatch, tmp_path):
    aar = agent_activity_report
    _stub_corpus(aar, monkeypatch, outcomes=[{"run_id": "run-aaa", "status": "success"}])
    _point_at_tmp(aar, monkeypatch, tmp_path)
    monkeypatch.setenv(aar.signal_client.TOKEN_ENV, "t")

    seen = {"bodies": []}

    def fake_urlopen(req, timeout=None):
        seen["bodies"].append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(aar.signal_client.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    on_disk = (tmp_path / "outcomes.json").read_text()
    [body] = [b for b in seen["bodies"] if b["kind"] == "activity-outcomes"]
    assert body["product"] == "platform"
    assert body["stream"] == "agent-activity-report"
    assert body["content"] == on_disk
    assert body["meta"]["job"] == "agent-activity-report"
    assert body["meta"]["generated_at"] == json.loads(on_disk)["generated_at"]


def test_stdout_mode_writes_no_file_and_posts_nothing(agent_activity_report, monkeypatch, tmp_path):
    """--stdout produces no report on disk, so nothing is recorded either."""
    aar = agent_activity_report
    _stub_corpus(aar, monkeypatch, outcomes=[{"run_id": "run-aaa", "status": "success"}])
    _point_at_tmp(aar, monkeypatch, tmp_path)

    posted = []
    monkeypatch.setattr(aar.signal_client, "post_report_snapshot",
                        lambda *a, **k: posted.append(a) or "created")
    monkeypatch.setattr("sys.argv", ["agent-activity-report", "--stdout"])

    assert aar.main() == 0
    assert posted == []
    assert not (tmp_path / "outcomes.json").exists()
    assert not (tmp_path / "sessions.json").exists()
    assert not (tmp_path / "tree_hashes.json").exists()


def test_outcomes_file_still_written_when_the_post_fails(agent_activity_report, monkeypatch, tmp_path):
    aar = agent_activity_report
    _stub_corpus(aar, monkeypatch, outcomes=[{"run_id": "run-aaa", "status": "success"}])
    _point_at_tmp(aar, monkeypatch, tmp_path)
    monkeypatch.setattr(aar.signal_client, "post_report_snapshot", lambda *a, **k: "error:boom")
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    assert (tmp_path / "outcomes.json").exists()
    assert json.loads((tmp_path / "outcomes.json").read_text())["outcome_count"] == 1


# --- the sessions summary carries no worker trees (CQ·640) ---------------------

def test_summary_has_no_worker_trees_and_keeps_other_fields(
        agent_activity_report, monkeypatch, tmp_path):
    aar = agent_activity_report
    with_tree = _session_with_tree("sess-1")
    without_tree = {
        "session_id": "sess-2", "kind": "agentctl", "product": "finch", "agent": "coder",
        "label": "l2", "task": "t2", "total_usd": 0.0, "worker_count": 0, "nodes": [],
    }
    _stub_corpus(aar, monkeypatch, sessions=[with_tree, without_tree])
    _point_at_tmp(aar, monkeypatch, tmp_path)
    calls = _capture_post_report_snapshot(monkeypatch, aar)
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    [summary_call] = [c for c in calls if c["kind"] == "activity-sessions-summary"]
    summary = json.loads(summary_call["text"])
    by_id = {s["session_id"]: s for s in summary["sessions"]}
    assert "nodes" not in by_id["sess-1"] and "nodes" not in by_id["sess-2"]
    assert by_id["sess-1"]["has_worker_tree"] is True
    assert by_id["sess-2"]["has_worker_tree"] is False
    assert by_id["sess-1"]["total_usd"] == 1.0 and by_id["sess-1"]["agent"] == "coder"
    assert summary_call["generated_at"] == summary["generated_at"]
    assert summary_call["meta"] is None  # no extra meta — matches the outcomes post's shape


# --- worker trees post once per change, dedup-keyed, and retry on failure ------

def test_unchanged_tree_posts_nothing_on_second_run(agent_activity_report, monkeypatch, tmp_path):
    aar = agent_activity_report
    sessions = [_session_with_tree("sess-1")]
    _stub_corpus(aar, monkeypatch, sessions=sessions)
    _point_at_tmp(aar, monkeypatch, tmp_path)
    calls = _capture_post_report_snapshot(monkeypatch, aar)
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    first_trees = [c for c in calls if c["kind"] == "activity-session-tree"]
    assert len(first_trees) == 1

    calls.clear()
    assert aar.main() == 0
    assert [c for c in calls if c["kind"] == "activity-session-tree"] == []


def test_changed_tree_posts_once_with_the_new_hash_and_dedup_key(
        agent_activity_report, monkeypatch, tmp_path):
    aar = agent_activity_report
    sessions = [_session_with_tree("sess-1")]
    _stub_corpus(aar, monkeypatch, sessions=sessions)
    _point_at_tmp(aar, monkeypatch, tmp_path)
    calls = _capture_post_report_snapshot(monkeypatch, aar)
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    [first] = [c for c in calls if c["kind"] == "activity-session-tree"]
    first_hash = first["meta"]["tree_sha256"]
    assert first["meta"]["session_id"] == "sess-1"
    assert first["dedup_key"] == f"activity-session-tree:sess-1:{first_hash}"

    calls.clear()
    # `usd`, unlike `task`/`label`, passes `_trim_node` unconditionally — this
    # mutation changes the trimmed tree regardless of this product's
    # task-text-public registry posture.
    sessions[0]["nodes"][0]["usd"] = 9.0
    assert aar.main() == 0
    [second] = [c for c in calls if c["kind"] == "activity-session-tree"]
    second_hash = second["meta"]["tree_sha256"]
    assert second_hash != first_hash
    assert second["meta"]["session_id"] == "sess-1"
    assert second["dedup_key"] == f"activity-session-tree:sess-1:{second_hash}"


def test_failed_tree_post_leaves_its_record_unchanged_for_retry(
        agent_activity_report, monkeypatch, tmp_path):
    aar = agent_activity_report
    sessions = [_session_with_tree("sess-1")]
    _stub_corpus(aar, monkeypatch, sessions=sessions)
    _point_at_tmp(aar, monkeypatch, tmp_path)
    _capture_post_report_snapshot(monkeypatch, aar,
                                  results={"activity-session-tree": "error:503"})
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    assert json.loads((tmp_path / "tree_hashes.json").read_text()) == {}


def test_deadline_stops_tree_posting_and_the_rest_post_next_run(
        agent_activity_report, monkeypatch, tmp_path):
    aar = agent_activity_report
    sessions = [_session_with_tree("sess-a", usd=1.0), _session_with_tree("sess-b", usd=2.0)]
    _stub_corpus(aar, monkeypatch, sessions=sessions)
    _point_at_tmp(aar, monkeypatch, tmp_path)
    calls = _capture_post_report_snapshot(monkeypatch, aar)
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    monkeypatch.setattr(aar, "_TREE_POST_DEADLINE_SECONDS", -1000)
    assert aar.main() == 0
    assert [c for c in calls if c["kind"] == "activity-session-tree"] == []
    assert json.loads((tmp_path / "tree_hashes.json").read_text()) == {}

    calls.clear()
    monkeypatch.setattr(aar, "_TREE_POST_DEADLINE_SECONDS", 600)
    assert aar.main() == 0
    posted_ids = {c["meta"]["session_id"] for c in calls if c["kind"] == "activity-session-tree"}
    assert posted_ids == {"sess-a", "sess-b"}


# --- a wrong-shaped tree record re-posts instead of crashing or skipping ------

@pytest.mark.parametrize("bad_json", ["null", "[]", '{"sess-1": 1}'])
def test_a_wrong_shaped_tree_record_re_posts_rather_than_crashing(
        agent_activity_report, monkeypatch, tmp_path, capsys, bad_json):
    """`tree_hashes.json` parsed to `null`, a list, or a dict whose value isn't
    a string (each a syntactically valid but wrong-shaped record — a corrupt
    or hand-edited file, not a missing one) must read as the empty record: the
    run completes and re-posts every session's tree, the same as a first run,
    rather than raising out of `post_session_trees` or silently posting
    nothing."""
    aar = agent_activity_report
    sessions = [_session_with_tree("sess-1")]
    _stub_corpus(aar, monkeypatch, sessions=sessions)
    _point_at_tmp(aar, monkeypatch, tmp_path)
    (tmp_path / "tree_hashes.json").write_text(bad_json)
    calls = _capture_post_report_snapshot(monkeypatch, aar)
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    posted = {c["meta"]["session_id"] for c in calls if c["kind"] == "activity-session-tree"}
    assert posted == {"sess-1"}
    assert "tree_hashes.json" in capsys.readouterr().err


def test_oversized_tree_is_refused_and_logged(agent_activity_report, monkeypatch, tmp_path, capsys):
    aar = agent_activity_report
    sessions = [_session_with_tree("sess-1")]
    _stub_corpus(aar, monkeypatch, sessions=sessions)
    _point_at_tmp(aar, monkeypatch, tmp_path)
    monkeypatch.setattr(aar.signal_client, "_MAX_REPORT_BYTES", 5)
    calls = _capture_post_report_snapshot(monkeypatch, aar)
    monkeypatch.setattr("sys.argv", ["agent-activity-report"])

    assert aar.main() == 0
    assert [c for c in calls if c["kind"] == "activity-session-tree"] == []
    err = capsys.readouterr().err
    assert "sess-1" in err
    assert json.loads((tmp_path / "tree_hashes.json").read_text()) == {}
