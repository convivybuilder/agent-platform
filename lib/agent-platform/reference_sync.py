"""The Bosun's client for the Library's reference-sync routes
(library/specs/reference-room-sync-over-the-listener): the knowledge index as
NDJSON rows and the knowledge repository as a `git bundle`, sent to a Library
running under its own account that cannot open a file or use a repository
the `agents` account built.

`agentctl kb sync` sends the index and the repository after it reindexes;
`agentctl kb merge` sends an incremental bundle holding a pull request's head
and `main` before asking the Library's own merge-admission gate. Both call
sites live in bin/agentctl, which also owns the credentialed git identity
(`_KbLibrary`/`_PlainGitLibrary`) this module's bundling fetches through;
this module stays free of that so it can be tested against real git
repositories and a fixture HTTP server with no App identity involved.

A single-account install holds no `reference.sync` credential at all
(comment 6997 on CQ·653): `read_credential()` answers `None`, and both call
sites make no sync call whatsoever rather than falling back to any other
credential.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import builder_root as BR
import vault_plane

# Comment 6997 on CQ·653: the file the credential lives in, overridable for a
# multi-entity install where each `<entity>-agents` account needs its own.
TOKEN_FILE_ENV = "LIBRARY_REFERENCE_SYNC_TOKEN_FILE"
_DEFAULT_TOKEN_RELPATH = Path(".orient-control") / "reference-sync-token"

# A bundle or the index rows, not a loopback status check — generous, but
# bounded so a hung Library does not hang `kb sync`/`kb merge` forever.
TIMEOUT = 60


def token_file() -> Path:
    """Where the reference-sync credential lives: `LIBRARY_REFERENCE_SYNC_TOKEN_FILE`
    when set and non-empty, else `~/.orient-control/reference-sync-token`
    under the real account home (never `$HOME`, for the same reason
    `builder_root.real_account_home` reads the passwd database rather than
    the environment)."""
    raw = os.environ.get(TOKEN_FILE_ENV, "")
    return Path(raw) if raw else BR.real_account_home() / _DEFAULT_TOKEN_RELPATH


def read_credential(path: Path | None = None) -> str | None:
    """The bearer token for the reference-sync routes, or `None` when the
    file `token_file()` names does not exist at all — a single-account
    install, which holds no such credential and makes no sync call."""
    p = token_file() if path is None else path
    if not p.exists():
        return None
    return p.read_text().strip()


def complete_clone_path() -> Path:
    """The dedicated, complete (non-shallow) clone this module bundles from.

    Never the shared knowledge checkout (`KNOWLEDGE_ROOT`): other processes
    read that tree, it may be shallow, and this must never fetch into it or
    change its refs. Lives under the builder root, alongside the platform's
    other per-account state (`registry.KNOWLEDGE_REPO`,
    `bosun_registration.BOSUN_SESSIONS_DB`)."""
    return BR.data_root() / "reference-sync" / "knowledge-complete.git"


def ensure_complete_clone(clone_path: Path) -> None:
    """Create the bare repository at `clone_path` if nothing is there yet.
    Fetching into it is the caller's own job, through whichever credentialed
    git identity it already holds — this only guarantees a bare repo exists
    to fetch into, and never fetches itself."""
    if (clone_path / "HEAD").exists():
        return
    clone_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "--quiet", str(clone_path)], check=True)


def is_shallow(repo: Path) -> bool:
    """True when `repo` is a shallow clone. A bundle built from one is
    refused by the Library as `bad_bundle` (library/specs/reference-room-
    sync-over-the-listener §2); the client refuses to even try."""
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--is-shallow-repository"],
                       capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "true"


def create_bundle(clone_path: Path, out_path: Path, refs: list[str], *,
                  since: str | None = None) -> subprocess.CompletedProcess:
    """`git bundle create out_path <refs>`, full when `since` is `None`, else
    incremental from `^since`. `refs` must already be ref NAMES as
    `clone_path` holds them — `refs/remotes/origin/...` — since a bundle
    records each ref verbatim under the name it is given, and the contract
    requires exactly that prefix."""
    args = ["git", "-C", str(clone_path), "bundle", "create", str(out_path)]
    if since:
        args.append(f"^{since}")
    args.extend(refs)
    return subprocess.run(args, capture_output=True, text=True)


def doc_columns(conn: sqlite3.Connection) -> list[str]:
    """The `docs` table's own column names, in schema order, read from the
    schema itself (`PRAGMA table_info`) rather than hand-copied — the
    contract's 18 keys are exactly these (library/specs/reference-room-sync-
    over-the-listener §2, 'Checked against the contract on 2026-11-06'), and
    reading them live means a column the indexer's schema gains or drops is
    reflected here with no second edit."""
    return [r[1] for r in conn.execute("PRAGMA table_info(docs)").fetchall()]


def build_index_ndjson(db_path: Path, commit: str) -> bytes:
    """The NDJSON body for `POST /reference/sync/index`: a first line naming
    `commit`, then one line per `docs` row with exactly its columns — never
    `embeddings`, a separate table this never reads. Each JSON-array column
    (`topics`, `audience`, ...) travels as the stored TEXT value itself, not
    re-parsed, exactly as the contract says."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cols = doc_columns(conn)
        select = ", ".join(cols)
        lines = [json.dumps({"commit": commit})]
        for row in conn.execute(f"SELECT {select} FROM docs ORDER BY id"):
            lines.append(json.dumps(dict(zip(cols, row))))
    finally:
        conn.close()
    return ("\n".join(lines) + "\n").encode("utf-8")


class SyncError(Exception):
    """A reference-sync HTTP call that did not succeed: a transport failure,
    a status the contract gives no structured body for, or a body that is
    not the JSON object the contract promises. Carries `status` ('403',
    '404', 'transport:<ExceptionName>', 'bad-body') and `detail`, so a caller
    reports it as a failed send and moves on — per comment 6997, a 403 or a
    404 must never fall back to another credential."""

    def __init__(self, status: str, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


def _parse_json_object(raw: bytes) -> dict:
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError) as e:
        raise SyncError("bad-body", str(e)) from e
    if not isinstance(body, dict):
        raise SyncError("bad-body", "response was not a JSON object")
    return body


# The three codes the contract gives a structured JSON body for on every
# route: 200 (success), 400 (bad_bundle / an index row refusal) and 409
# (missing_prerequisite / not_fast_forward, the repository route only).
# Anything else — 401, 403, 404, a 5xx, a redirect this opener refuses — is
# not a case the caller branches on, so it is raised as `SyncError` instead
# of handed back as a status to inspect.
_STRUCTURED_STATUSES = (200, 400, 409)


def _call(method: str, path: str, token: str, *, data: bytes | None = None,
          content_type: str | None = None) -> "tuple[int, dict]":
    """One call to a Library reference-sync route. Returns `(status, body)`
    for any of `_STRUCTURED_STATUSES`; raises `SyncError` for everything
    else, including a transport failure."""
    headers = vault_plane.library_headers(token=token)
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(vault_plane.library_url(path), data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, _parse_json_object(resp.read())
    except urllib.error.HTTPError as e:
        raw = e.read()
        if e.code in _STRUCTURED_STATUSES:
            return e.code, _parse_json_object(raw)
        raise SyncError(str(e.code), raw.decode("utf-8", "replace")) from e
    except urllib.error.URLError as e:
        raise SyncError(f"transport:{e.__class__.__name__}", str(e)) from e


def get_sync_state(token: str) -> dict:
    """`GET /reference/sync` → `{"index_commit": sha|None, "repository_commit":
    sha|None}`. Raises `SyncError` on anything but 200."""
    status, body = _call("GET", "/reference/sync", token)
    if status != 200:
        raise SyncError(str(status), json.dumps(body))
    return body


def post_repository_bundle(token: str, bundle_bytes: bytes) -> "tuple[int, dict]":
    """`POST /reference/sync/repository`. Returns `(status, body)` for 200,
    400 (`bad_bundle`) or 409 (`missing_prerequisite`/`not_fast_forward`) —
    the caller branches on `status` and `body['reason']`."""
    return _call("POST", "/reference/sync/repository", token, data=bundle_bytes,
                content_type="application/octet-stream")


def post_index(token: str, ndjson_bytes: bytes) -> "tuple[int, dict]":
    """`POST /reference/sync/index`. Returns `(status, body)` for 200 or 400
    (a missing/unknown key, a bad first line, ...)."""
    return _call("POST", "/reference/sync/index", token, data=ndjson_bytes,
                content_type="application/x-ndjson")
