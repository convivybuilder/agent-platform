"""reference_sync.py — the Bosun's client for the Library's reference-sync
routes (library/specs/reference-room-sync-over-the-listener, CQ·653): the
knowledge index as NDJSON rows and the knowledge repository as a `git
bundle`, sent to a Library running under its own account.

Each test drives a real git repository (and, for the HTTP calls, a real
fixture Library over a loopback socket) rather than mocking the plumbing —
the seam this module exists to cross is between git/sqlite and the wire.
"""
from __future__ import annotations

import http.server
import json
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

import reference_sync as REFSYNC
import vault_plane

REPO = Path(__file__).resolve().parent.parent
SCHEMA = REPO / "lib" / "knowledge" / "schema.sql"


def _git(repo: Path, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True,
                          check=False)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--quiet", "--initial-branch=main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    return path


def _commit(repo: Path, rel: str, text: str, msg: str = "x") -> str:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", msg)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


# --- credential resolution ----------------------------------------------------


def test_read_credential_is_none_when_the_named_file_does_not_exist(monkeypatch, tmp_path):
    monkeypatch.setenv("LIBRARY_REFERENCE_SYNC_TOKEN_FILE", str(tmp_path / "absent"))
    assert REFSYNC.read_credential() is None


def test_read_credential_reads_the_env_named_file_over_the_default(monkeypatch, tmp_path):
    f = tmp_path / "token"
    f.write_text("sekrit-token\n")
    monkeypatch.setenv("LIBRARY_REFERENCE_SYNC_TOKEN_FILE", str(f))
    assert REFSYNC.read_credential() == "sekrit-token"


def test_token_file_falls_back_to_the_default_path_when_the_env_is_unset(monkeypatch):
    monkeypatch.delenv("LIBRARY_REFERENCE_SYNC_TOKEN_FILE", raising=False)
    assert REFSYNC.token_file() == REFSYNC.BR.real_account_home() / ".orient-control" / "reference-sync-token"


# --- the NDJSON index body -----------------------------------------------------


@pytest.fixture
def indexed_db(tmp_path):
    """A real index, built by the repo's own indexer, with one document."""
    import indexer
    root = tmp_path / "knowledge"
    (root / "projects" / "platform" / "reference").mkdir(parents=True)
    db = tmp_path / "index.db"
    orig = {"KNOWLEDGE": indexer.KNOWLEDGE, "PROJECTS": indexer.PROJECTS,
           "DB": indexer.DB, "SCHEMA": indexer.SCHEMA}
    indexer.KNOWLEDGE = root
    indexer.PROJECTS = root / "projects"
    indexer.DB = db
    indexer.SCHEMA = SCHEMA
    try:
        indexer.ensure_db()
        doc = root / "projects" / "platform" / "reference" / "alpha.md"
        doc.write_text(
            "---\nid: platform/reference/alpha\nkind: reference\nproject: platform\n"
            "title: Alpha\nstatus: current\naudience: [architect]\n"
            "last_reviewed: 2026-07-24\nauthors: [operator]\ntopics: [one, two]\n"
            "---\n\nBody text.\n")
        res = indexer.index_paths(["projects/platform/reference/alpha.md"])
        assert res["indexed"] == 1
        yield db
    finally:
        for k, v in orig.items():
            setattr(indexer, k, v)


def test_doc_columns_is_exactly_the_contracts_18_keys(indexed_db):
    conn = sqlite3.connect(f"file:{indexed_db}?mode=ro", uri=True)
    try:
        cols = REFSYNC.doc_columns(conn)
    finally:
        conn.close()
    assert cols == [
        "id", "source", "source_ref", "kind", "project", "title", "status",
        "topics", "audience", "applies_to", "depends_on", "last_reviewed",
        "authors", "body", "body_hash", "notion_view", "updated_at",
        "frontmatter_extra",
    ]


def test_build_index_ndjson_rows_match_the_docs_table_exactly(indexed_db):
    body = REFSYNC.build_index_ndjson(indexed_db, "deadbeef" * 5)
    lines = body.decode("utf-8").splitlines()
    assert json.loads(lines[0]) == {"commit": "deadbeef" * 5}
    assert len(lines) == 2

    conn = sqlite3.connect(f"file:{indexed_db}?mode=ro", uri=True)
    try:
        cols = REFSYNC.doc_columns(conn)
        row = conn.execute(f"SELECT {', '.join(cols)} FROM docs").fetchone()
    finally:
        conn.close()
    assert json.loads(lines[1]) == dict(zip(cols, row))
    assert set(json.loads(lines[1])) == set(cols)


def test_build_index_ndjson_carries_a_json_array_column_as_its_stored_text(indexed_db):
    """`topics` is itself a JSON array, stored as TEXT. The contract says it
    travels as that stored text, not re-parsed into a nested JSON array."""
    body = REFSYNC.build_index_ndjson(indexed_db, "c" * 40)
    row = json.loads(body.decode("utf-8").splitlines()[1])
    assert isinstance(row["topics"], str)
    assert json.loads(row["topics"]) == ["one", "two"]


# --- shallow refusal ------------------------------------------------------------


def test_is_shallow_is_false_for_a_complete_clone(tmp_path):
    origin = _init_repo(tmp_path / "origin")
    _commit(origin, "f.txt", "one\n")
    _commit(origin, "f.txt", "two\n")
    clone = tmp_path / "complete"
    subprocess.run(["git", "clone", "--quiet", str(origin), str(clone)],
                   capture_output=True, text=True, check=True)
    assert REFSYNC.is_shallow(clone) is False


def test_is_shallow_is_true_for_a_shallow_clone(tmp_path):
    """`--depth` is silently ignored on a plain local-path clone (git warns
    'use file:// instead'), so the source is named as a `file://` URL to get
    a REAL shallow clone rather than a full one that would make this
    assertion vacuous."""
    origin = _init_repo(tmp_path / "origin")
    _commit(origin, "f.txt", "one\n")
    _commit(origin, "f.txt", "two\n")
    clone = tmp_path / "shallow"
    subprocess.run(["git", "clone", "--quiet", "--depth", "1", f"file://{origin}", str(clone)],
                   capture_output=True, text=True, check=True)
    assert REFSYNC.is_shallow(clone) is True


# --- bundling: full vs incremental, and ref naming -----------------------------


@pytest.fixture
def complete_clone(tmp_path):
    """A complete (non-bare, non-shallow) clone with `main` at two commits,
    with `refs/remotes/origin/main` set up the way the dedicated bundling
    clone holds it (a plain `git clone` already gives a non-bare clone that
    ref under `refs/remotes/origin/main`)."""
    origin = _init_repo(tmp_path / "origin")
    first = _commit(origin, "f.txt", "one\n")
    second = _commit(origin, "f.txt", "two\n")
    clone = tmp_path / "complete"
    subprocess.run(["git", "clone", "--quiet", str(origin), str(clone)],
                   capture_output=True, text=True, check=True)
    return clone, first, second


def test_a_full_bundle_carries_the_whole_history(complete_clone, tmp_path):
    clone, first, second = complete_clone
    out = tmp_path / "full.bundle"
    r = REFSYNC.create_bundle(clone, out, ["refs/remotes/origin/main"])
    assert r.returncode == 0, r.stderr
    verify = subprocess.run(["git", "bundle", "verify", str(out)],
                            capture_output=True, text=True)
    assert verify.returncode == 0
    assert "records a complete history" in verify.stdout + verify.stderr

    # Unlike an incremental bundle, a full one stands alone against an empty repo.
    empty = tmp_path / "empty"
    subprocess.run(["git", "init", "--quiet", "--bare", str(empty)], check=True)
    fetch = subprocess.run(
        ["git", "-C", str(empty), "fetch", "--quiet", str(out),
         "refs/remotes/origin/main:refs/remotes/origin/main"],
        capture_output=True, text=True)
    assert fetch.returncode == 0, fetch.stderr


def test_an_incremental_bundle_names_only_commits_since_the_base(complete_clone, tmp_path):
    clone, first, second = complete_clone
    out = tmp_path / "incremental.bundle"
    r = REFSYNC.create_bundle(clone, out, ["refs/remotes/origin/main"], since=first)
    assert r.returncode == 0, r.stderr
    heads = subprocess.run(["git", "bundle", "list-heads", str(out)],
                           capture_output=True, text=True)
    assert heads.returncode == 0
    assert heads.stdout.strip().endswith("refs/remotes/origin/main")
    # The bundle is incremental: it does not stand alone against an empty repo,
    # whereas a full bundle of the same ref does.
    empty = tmp_path / "empty"
    subprocess.run(["git", "init", "--quiet", "--bare", str(empty)], check=True)
    fetch = subprocess.run(
        ["git", "-C", str(empty), "fetch", "--quiet", str(out),
         "refs/remotes/origin/main:refs/remotes/origin/main"],
        capture_output=True, text=True)
    assert fetch.returncode != 0, "an incremental bundle must not stand alone"


def test_bundle_list_heads_shows_only_refs_remotes_origin_refs(complete_clone, tmp_path):
    clone, first, second = complete_clone
    out = tmp_path / "full.bundle"
    r = REFSYNC.create_bundle(clone, out, ["refs/remotes/origin/main"])
    assert r.returncode == 0, r.stderr
    heads = subprocess.run(["git", "bundle", "list-heads", str(out)],
                           capture_output=True, text=True, check=True)
    ref_names = [line.split()[1] for line in heads.stdout.splitlines() if line.strip()]
    assert ref_names and all(name.startswith("refs/remotes/origin/") for name in ref_names)


# --- the HTTP calls, against a fixture Library ---------------------------------


class _FixtureLibrary:
    """A local HTTP server standing in for the three reference-sync routes
    (library/specs/reference-room-sync-over-the-listener §2). Records every
    request as `(method, path, body_bytes)`; `repository_answers` and
    `index_answers` are queues of `(status, body_dict)` consumed in order,
    falling back to a bare 200 once exhausted."""

    def __init__(self):
        self.requests = []
        self.sync_state = {"index_commit": None, "repository_commit": None}
        self.sync_status = 200
        self.repository_answers = []
        self.index_answers = []
        state = self

        class H(http.server.BaseHTTPRequestHandler):
            def _body(self):
                n = int(self.headers.get("Content-Length", 0))
                return self.rfile.read(n) if n else b""

            def _send(self, status, body):
                payload = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                state.requests.append(("GET", self.path, self._body()))
                if self.path == "/reference/sync":
                    if state.sync_status != 200:
                        self._send(state.sync_status, {"error": "refused"})
                        return
                    self._send(200, state.sync_state)
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self):
                body = self._body()
                state.requests.append(("POST", self.path, body))
                if self.path == "/reference/sync/repository":
                    queue = state.repository_answers
                elif self.path == "/reference/sync/index":
                    queue = state.index_answers
                else:
                    self._send(404, {"error": "not found"})
                    return
                status, resp = queue.pop(0) if queue else (200, {"ok": True})
                self._send(status, resp)

            def log_message(self, *a):
                pass

        self._srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self._srv.server_port}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def fixture_library(monkeypatch):
    srv = _FixtureLibrary()
    monkeypatch.setattr(vault_plane, "LIBRARY_BASE_URL", srv.url)
    yield srv
    srv.close()


def test_get_sync_state_reads_both_commits(fixture_library):
    fixture_library.sync_state = {"index_commit": "a" * 40, "repository_commit": "b" * 40}
    state = REFSYNC.get_sync_state("tok")
    assert state == {"index_commit": "a" * 40, "repository_commit": "b" * 40}
    assert fixture_library.requests == [("GET", "/reference/sync", b"")]


def test_post_repository_bundle_sends_the_bytes_and_reads_the_status(fixture_library):
    fixture_library.repository_answers = [(200, {"repository_commit": "c" * 40})]
    status, body = REFSYNC.post_repository_bundle("tok", b"BUNDLE-BYTES")
    assert (status, body) == (200, {"repository_commit": "c" * 40})
    method, path, sent = fixture_library.requests[0]
    assert (method, path, sent) == ("POST", "/reference/sync/repository", b"BUNDLE-BYTES")


def test_post_repository_bundle_returns_a_409_missing_prerequisite_structured(fixture_library):
    fixture_library.repository_answers = [
        (409, {"reason": "missing_prerequisite", "repository_commit": "d" * 40})]
    status, body = REFSYNC.post_repository_bundle("tok", b"x")
    assert status == 409
    assert body["reason"] == "missing_prerequisite"


def test_post_index_returns_a_400_structured(fixture_library):
    fixture_library.index_answers = [(400, {"line": 2, "key": "status"})]
    status, body = REFSYNC.post_index("tok", b'{"commit":"x"}\n')
    assert (status, body) == (400, {"line": 2, "key": "status"})


@pytest.mark.parametrize("status", [403, 404])
def test_a_403_or_404_raises_sync_error_rather_than_a_structured_result(fixture_library, status):
    fixture_library.sync_status = status
    with pytest.raises(REFSYNC.SyncError) as exc:
        REFSYNC.get_sync_state("tok")
    assert exc.value.status == str(status)


def test_a_transport_failure_raises_sync_error(monkeypatch):
    monkeypatch.setattr(vault_plane, "LIBRARY_BASE_URL", "http://127.0.0.1:1")
    with pytest.raises(REFSYNC.SyncError) as exc:
        REFSYNC.get_sync_state("tok")
    assert exc.value.status.startswith("transport:")
