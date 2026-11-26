"""bin/kb-telemetry-post (CQ·644, issue_01M6F1Q3YSS0420760FVJ6EA24) — the
hourly batch step that posts each kb-query / kb-materialization record
`lib/knowledge/kb_telemetry.py`'s callers (mcp-kb-server, knowledge-ctx)
append, as its own Archives memory, from a resumable byte offset.

Every record here is synthetic — the live `~/.knowledge-index/*.jsonl` files
hold operator query text and are never read by this suite.
"""
from __future__ import annotations

import json

import pytest


class _CreatedResp:
    status = 201
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _write_lines(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


@pytest.fixture
def wired(kb_telemetry_post, monkeypatch, tmp_path):
    """Point the module at fixture state + fixture query/materialization
    files, and a fake Library that records every posted payload — the
    `fake_urlopen` shape `tests/test_velocity_report.py`'s Archives-record
    tests already use for `signal_client`'s real callers."""
    m = kb_telemetry_post
    monkeypatch.setattr(m, "STATE_DIR", tmp_path / "state")
    query_log = tmp_path / "kb-queries.jsonl"
    individuate_log = tmp_path / "kb-materializations.jsonl"
    monkeypatch.setattr(m.kb_telemetry, "QUERY_LOG", query_log)
    monkeypatch.setattr(m.kb_telemetry, "INDIVIDUATE_LOG", individuate_log)
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)
    return m, query_log, individuate_log, posted


def test_each_kind_blob_and_metadata(wired):
    m, query_log, individuate_log, posted = wired
    query_record = {"ts": "2026-11-09T12:00:00+00:00", "tool": "kb_search", "results": 3}
    materialize_record = {"ts": "2026-11-09T12:05:00+00:00", "outcome": "written", "agents": 7}
    _write_lines(query_log, [query_record])
    _write_lines(individuate_log, [materialize_record])

    # Seed the state as though these lines already existed before this job's
    # very first run, so this pass posts them instead of treating them as
    # pre-existing history to skip (see the first-run tests below for that).
    m.save_state(m._state_path(), {str(query_log): 0, str(individuate_log): 0})

    assert m.main() == 0

    assert {p["kind"] for p in posted} == {"kb-query", "kb-materialization"}

    [query_post] = [p for p in posted if p["kind"] == "kb-query"]
    assert query_post["product"] == "platform"
    assert query_post["stream"] == "kb-telemetry-post"
    assert query_post["content"] == m.signal_client.canonical_json(query_record)
    assert query_post["meta"] == {"job": "kb-telemetry-post",
                                  "generated_at": query_record["ts"]}
    assert query_post["dedup_key"] == m.signal_client.record_dedup_key(
        "kb-query", query_record)

    [materialize_post] = [p for p in posted if p["kind"] == "kb-materialization"]
    assert materialize_post["content"] == m.signal_client.canonical_json(materialize_record)
    assert materialize_post["meta"]["generated_at"] == materialize_record["ts"]
    assert materialize_post["dedup_key"] == m.signal_client.record_dedup_key(
        "kb-materialization", materialize_record)


def test_a_resubmitted_record_sends_the_same_dedup_key(wired):
    m, query_log, individuate_log, posted = wired
    record = {"ts": "2026-11-09T12:00:00+00:00", "tool": "kb_get", "found": True}
    _write_lines(query_log, [record])

    offset_first, _ = m.post_new_lines(query_log, "kb-query", 0)
    offset_second, _ = m.post_new_lines(query_log, "kb-query", 0)  # resubmit

    assert len(posted) == 2
    assert posted[0]["dedup_key"] == posted[1]["dedup_key"]
    assert offset_first == offset_second


def test_first_run_posts_nothing_and_records_the_offset(wired):
    m, query_log, individuate_log, posted = wired
    _write_lines(query_log, [{"ts": "t", "tool": "kb_search"}] * 3)
    _write_lines(individuate_log, [{"ts": "t", "outcome": "written"}] * 2)

    assert m.main() == 0

    assert posted == []
    state = m.load_state(m._state_path())
    assert state[str(query_log)] == query_log.stat().st_size
    assert state[str(individuate_log)] == individuate_log.stat().st_size


def test_a_later_run_posts_only_the_appended_lines(wired):
    m, query_log, individuate_log, posted = wired
    old = {"ts": "2026-11-09T12:00:00+00:00", "tool": "kb_search"}
    _write_lines(query_log, [old])
    individuate_log.write_text("")

    assert m.main() == 0            # first run: records the offset, posts nothing
    assert posted == []

    new = {"ts": "2026-11-09T13:00:00+00:00", "tool": "kb_get"}
    with query_log.open("a") as fh:
        fh.write(json.dumps(new) + "\n")

    assert m.main() == 0            # second run: only the appended line
    assert len(posted) == 1
    assert json.loads(posted[0]["content"]) == new


def test_a_partial_last_line_is_not_posted(wired):
    m, query_log, individuate_log, posted = wired
    complete = {"ts": "2026-11-09T12:00:00+00:00", "tool": "kb_search"}
    complete_line = json.dumps(complete) + "\n"
    query_log.write_text(complete_line + '{"ts": "2026-11-09T13:00:00+00:00", "to')
    individuate_log.write_text("")

    m.save_state(m._state_path(), {str(query_log): 0, str(individuate_log): 0})
    assert m.main() == 0

    assert len(posted) == 1
    assert json.loads(posted[0]["content"]) == complete

    state = m.load_state(m._state_path())
    assert state[str(query_log)] == len(complete_line)


def test_a_failed_post_leaves_the_offset_at_the_last_record_that_posted(wired, monkeypatch):
    m, query_log, individuate_log, posted = wired
    first = {"ts": "t1", "tool": "kb_search"}
    second = {"ts": "t2", "tool": "kb_get"}
    _write_lines(query_log, [first, second])

    calls = {"n": 0}

    def flaky_post_signal(payload, **k):
        calls["n"] += 1
        return "created" if calls["n"] == 1 else "error:503"

    monkeypatch.setattr(m.signal_client, "post_signal", flaky_post_signal)

    new_offset, tally = m.post_new_lines(query_log, "kb-query", 0)

    assert tally == {"posted": 1, "failed": 1, "malformed": 0}
    assert new_offset == len(json.dumps(first) + "\n")


def test_a_credential_shaped_query_is_redacted_before_posting(wired):
    """CQ·644 round 2 (security review): `query` is text an agent typed, not
    text the platform authored, and can hold a credential-shaped value. Built
    by concatenation so no literal secret-shaped string sits in this file."""
    m, query_log, individuate_log, posted = wired
    fake_key = "sk-" + "A1b2C3d4E5f6G7h8"
    query_record = {
        "ts": "2026-11-10T09:00:00+00:00", "tool": "kb_search",
        "query": f"find notes about {fake_key} rotation",
        "results": 0,
    }
    _write_lines(query_log, [query_record])
    m.save_state(m._state_path(), {str(query_log): 0, str(individuate_log): 0})

    assert m.main() == 0

    [query_post] = [p for p in posted if p["kind"] == "kb-query"]
    posted_record = json.loads(query_post["content"])
    assert fake_key not in posted_record["query"]
    assert posted_record["query"] == "find notes about sk-[redacted] rotation"
    # Everything else about the record is untouched.
    assert posted_record["ts"] == query_record["ts"]
    assert posted_record["results"] == 0


def test_a_credential_shaped_filter_value_is_redacted_before_posting(wired):
    m, query_log, individuate_log, posted = wired
    fake_token = "token=" + "zz9yy8xx7ww6vv5u"
    query_record = {
        "ts": "2026-11-10T09:05:00+00:00", "tool": "kb_search",
        "query": "ordinary search terms",
        "filters": {"kind": "architecture", "applies_to": fake_token},
    }
    _write_lines(query_log, [query_record])
    m.save_state(m._state_path(), {str(query_log): 0, str(individuate_log): 0})

    assert m.main() == 0

    [query_post] = [p for p in posted if p["kind"] == "kb-query"]
    posted_record = json.loads(query_post["content"])
    assert fake_token not in posted_record["filters"]["applies_to"]
    assert posted_record["filters"]["applies_to"] == "token=[redacted]"
    # A structured filter value (not caller free text) is left alone.
    assert posted_record["filters"]["kind"] == "architecture"
    # An ordinary query with nothing credential-shaped posts unchanged.
    assert posted_record["query"] == "ordinary search terms"


def test_a_credential_shaped_unresolved_id_is_redacted_before_posting(wired):
    """CQ·644 round 3 (security review): `kb_get`'s `id` is free text the
    caller typed when it did not resolve to a document (`found` is False) —
    same as `query`, it can hold a credential-shaped value."""
    m, query_log, individuate_log, posted = wired
    fake_token = "token=" + "qq1ww2ee3rr4tt5y"
    record = {
        "ts": "2026-11-10T09:10:00+00:00", "tool": "kb_get",
        "id": fake_token, "found": False,
    }
    _write_lines(query_log, [record])
    m.save_state(m._state_path(), {str(query_log): 0, str(individuate_log): 0})

    assert m.main() == 0

    [query_post] = [p for p in posted if p["kind"] == "kb-query"]
    posted_record = json.loads(query_post["content"])
    assert fake_token not in posted_record["id"]
    assert posted_record["id"] == "token=[redacted]"
    assert posted_record["found"] is False


def test_a_resolved_id_the_sanitiser_would_otherwise_change_posts_exact(wired):
    """CQ·644 round 3: an `id` for which `found` is True named a real row in
    the index and cannot be a pasted credential, so it is left exact even
    when it happens to match the credential-prefix shape — a document slug
    can contain `key=`-looking text with no secret behind it."""
    m, query_log, individuate_log, posted = wired
    fake_id = "widget/decisions/0099-key=A1b2C3d4E5f6"
    # Prove the sanitiser would change this value if applied, so the
    # assertion below cannot pass vacuously.
    assert m.signal_client.sanitise(fake_id) != fake_id

    record = {
        "ts": "2026-11-10T09:15:00+00:00", "tool": "kb_get",
        "id": fake_id, "found": True,
    }
    _write_lines(query_log, [record])
    m.save_state(m._state_path(), {str(query_log): 0, str(individuate_log): 0})

    assert m.main() == 0

    [query_post] = [p for p in posted if p["kind"] == "kb-query"]
    posted_record = json.loads(query_post["content"])
    assert posted_record["id"] == fake_id


def test_a_credential_shaped_topics_project_is_redacted_before_posting(wired):
    """CQ·644 round 3: `kb_list_topics`'s top-level `project` is the
    caller's own filter argument and can hold a credential-shaped value."""
    m, query_log, individuate_log, posted = wired
    fake_token = "token=" + "mm3nn4oo5pp6qq7r"
    record = {
        "ts": "2026-11-10T09:20:00+00:00", "tool": "kb_list_topics",
        "project": fake_token, "topics": 5,
    }
    _write_lines(query_log, [record])
    m.save_state(m._state_path(), {str(query_log): 0, str(individuate_log): 0})

    assert m.main() == 0

    [query_post] = [p for p in posted if p["kind"] == "kb-query"]
    posted_record = json.loads(query_post["content"])
    assert fake_token not in posted_record["project"]
    assert posted_record["project"] == "token=[redacted]"


def test_a_shrunk_file_restarts_its_offset_at_zero(wired):
    m, query_log, individuate_log, posted = wired
    record = {"ts": "t1", "tool": "kb_search"}
    _write_lines(query_log, [record])

    # A stored offset past the current end of file (the file was rotated or
    # truncated since it was last recorded) restarts at 0 rather than seeking
    # past EOF and reading nothing forever.
    new_offset, tally = m.post_new_lines(query_log, "kb-query", 10_000)

    assert tally["posted"] == 1
    assert new_offset == len(json.dumps(record) + "\n")
    assert posted[0]["content"] == m.signal_client.canonical_json(record)
