"""Tests for bin/kb-eval-report (platform/decisions/0084, CQ·645): runs the
sibling bin/kb-eval and records the evaluation in the Archives.

`run_kb_eval` is stubbed in every test here — none of these need the real
kb-eval / FastMCP / knowledge index. The fixture Library is the same fake
`urlopen` shape test_velocity_report.py and test_agent_cost_report.py use:
it stands in for the Library's POST /api/signals endpoint and lets a test
read back the kind, the blob and the metadata of what was actually sent.
"""
from __future__ import annotations

import json
import subprocess


class _CreatedResp:
    status = 201

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _stub_kb_eval_writes(m, monkeypatch, out_text, returncode=0):
    """Stand in for the real `bin/kb-eval` subprocess: writes `out_text` to
    the `--out` path it was given and returns `returncode`, never touching a
    real index or FastMCP."""
    def fake_run(argv, capture_output=True, text=True):
        out_path = argv[argv.index("--out") + 1]
        with open(out_path, "w") as fh:
            fh.write(out_text)
        return subprocess.CompletedProcess(argv, returncode, stdout="", stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)


def test_main_writes_the_disk_file_and_posts_the_snapshot(kb_eval_report, monkeypatch, tmp_path):
    m = kb_eval_report
    report = {"generated": "2026-11-10T06:15:00+00:00", "cases": 3,
              "overall": {"n": 3, "recall@1": 1.0}}
    report_text = json.dumps(report, indent=2)
    _stub_kb_eval_writes(m, monkeypatch, report_text)
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)

    out_path = tmp_path / "kb-eval.json"
    assert m.main(["--out", str(out_path)]) == 0

    on_disk = out_path.read_text()
    assert on_disk == report_text, "the disk file kb-eval writes must still be written"

    snapshots = [p for p in posted if p["kind"] == "kb-eval"]
    assert len(snapshots) == 1
    body = snapshots[0]
    assert body["product"] == "platform"
    assert body["content"] == on_disk
    assert body["meta"]["job"] == "kb-eval-report"
    assert body["meta"]["generated_at"] == report["generated"]


def test_report_file_still_written_when_the_snapshot_post_fails(kb_eval_report, monkeypatch, tmp_path):
    m = kb_eval_report
    report_text = json.dumps({"generated": "2026-11-10T06:15:00+00:00", "cases": 0})
    _stub_kb_eval_writes(m, monkeypatch, report_text)
    monkeypatch.setattr(m.signal_client, "post_report_snapshot", lambda *a, **k: "error:boom")

    out_path = tmp_path / "kb-eval.json"
    assert m.main(["--out", str(out_path)]) == 0
    assert out_path.read_text() == report_text


def test_a_kb_eval_failure_is_not_posted_and_propagates_the_exit_code(
        kb_eval_report, monkeypatch, tmp_path):
    m = kb_eval_report
    _stub_kb_eval_writes(m, monkeypatch, "irrelevant", returncode=1)

    posted = []
    monkeypatch.setattr(m.signal_client, "post_report_snapshot",
                        lambda *a, **k: posted.append(a) or "created")

    out_path = tmp_path / "kb-eval.json"
    assert m.main(["--out", str(out_path)]) == 1
    assert not posted, "a failed kb-eval run must never be posted as if it succeeded"


def test_a_missing_generated_field_falls_back_to_now(kb_eval_report, monkeypatch, tmp_path):
    m = kb_eval_report
    report_text = json.dumps({"cases": 0})  # no "generated" key
    _stub_kb_eval_writes(m, monkeypatch, report_text)

    captured = {}

    def fake_post(kind, job, text, generated_at, **kw):
        captured["kind"] = kind
        captured["job"] = job
        captured["generated_at"] = generated_at
        return "created"

    monkeypatch.setattr(m.signal_client, "post_report_snapshot", fake_post)

    out_path = tmp_path / "kb-eval.json"
    assert m.main(["--out", str(out_path)]) == 0
    assert captured["kind"] == "kb-eval"
    assert captured["job"] == "kb-eval-report"
    assert captured["generated_at"], "must fall back to a real timestamp, not an empty string"
