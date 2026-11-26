"""merge_notice — slice S2 of the merge-notice plan
(platform/specs/merge-notice-plan).

The operator asked on 2026-11-10 that a crew session learn its pull request
merged without him typing "1532 is in" into each pane. Slice S1 records the
opening crew per pull request; a later slice, S3, delivers a crew's queued
notices into its live session. This module is the queue between the two:
every merged pull request `enqueue_merge_notice` is called on lands exactly
one durable notice, kept for the crew that opened it, unless that crew has
opted out, until S3 marks it delivered or collided.

S1'S INTERFACE, coded against here but not yet on `main`:
`pr_crew_record.read_pr_crew(repo: str, pr: int) -> dict | None`, returning
`{repo, pr, crew, run_id, opened_at, source}` or `None`. `_read_pr_crew`
below imports that module at CALL time, not at module import time, so this
module still imports cleanly before S1 lands; a test stubs `_read_pr_crew`
itself rather than needing the real module to exist. The ImportError that
import raises until S1 lands is caught inside `_read_pr_crew` itself and
read as "no S1 record", the same as a real `None` return, so every call
before S1 merges takes `_resolve_crew`'s repo-owner fallback rather than
raising out of `enqueue_merge_notice`. Once S1 merges, the lazy import
resolves with no further change here.

NOTHING FROM THE PULL REQUEST ITSELF — title, body, branch, author — ever
reaches a queued notice. Whoever opened the PR chose that text, and a
notice line is a trust boundary: `repo`, `pr`, the merge commit `sha` and
`merged_at` all come from the Bosun's own GitHub App read
(`bosun_merge_reconcile.confirm_merge_on_github`, reused rather than
duplicated — this module mints no GitHub client of its own), and the linked
work item, when there is one, is a key the Library's own `pr-open` queue
minted, read through `bosun_merge_reconcile.find_pr_open_item`.

VALIDATION. Every field is checked before anything is written; any failure
returns `"dropped:<field>"` and writes nothing — `repo` must be an
owner/name the project registry lists, `pr` a positive int, `sha` a 40-hex
commit id, `merged_at` a UTC ISO 8601 timestamp, and the linked item key
either absent or shaped like the Library's own issue ids. The crew name is
checked once more, against the registry's own slug shape, at the point this
module turns it into a path component — a defence against a path built from
an unchecked string, independent of whatever `read_pr_crew` or the registry
itself attests to.

OPT-OUT. A crew's registry entry (the same `projects.load()` scan
`_resolve_crew`'s repo-owner fallback already walks) may carry
`merge_notices: false`; absent or `true` leaves notices on. An opted-out
crew's merge gets no line, and `enqueue_merge_notice` returns
`"skipped:opted_out"` before either the GitHub or the Library read runs.

STORAGE. `~/.local/state/convivy/merge-notices/<crew>.jsonl`, directory
0700, file 0600 — one JSON line per notice, appended. Idempotency on
`(repo, pr)` is checked across EVERY crew's outbox, not just the one a given
call would write to, under one exclusive `fcntl.flock` on a lock file in
that directory: `bosun_merge_reconcile`'s own post-merge route and
`bin/pr-state-capture`'s MERGED-transition detector both call
`enqueue_merge_notice` for the same merged pull request, from two different
processes that can race, and the lock plus the cross-crew scan are what
make the two produce exactly one line between them.

A line's `state` is `queued`, `delivered`, `collided`, or `unconfirmed` — S3
marks a notice `collided`, beside `delivered`, when its delivery attempt
found other text already in the input line, and `unconfirmed` when the
paste and Enter went out but the transcript never showed them landing;
either way the notice is never retried. Every full-file rewrite this module
does (`mark_delivered`, `mark_collided`, `mark_unconfirmed`) drops a
`delivered`, `collided`, or `unconfirmed` line whose `delivered_at` is more
than 30 days old; a `queued` line is never dropped, whatever its age.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import bosun_merge_reconcile as BMR
import issue_client as IC
import projects

# A 40-character lowercase hex commit id — `bosun_merge_reconcile._COMMIT_SHA_RE`'s
# own shape, duplicated rather than imported: that name is a private attribute
# of a sibling module, not a name this module's own callers should depend on
# staying put.
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# A Library issue id — `bin/agentctl`'s own `_ISSUE_ID_RE` shape (a `person_`
# ULID uses the same Crockford base32 alphabet; see `projects.PERSON_ID_RE`'s
# own comment), duplicated for the same reason `_SHA_RE` above is.
_ITEM_KEY_RE = re.compile(r"^issue_[0-9A-HJKMNP-TV-Z]{26}$")

# A registry slug shape — `crew_registration._SLUG_OK`'s own rule, duplicated
# rather than imported for the same reason the two patterns above are. Checked
# here on the CREW name specifically, right before it becomes a path
# component: the registry's own `crew` field is only type-checked
# (`projects.valid_crew`), never shape-checked, so this is this module's own
# defence against a path built from an unchecked string, not a re-assertion
# of a rule the registry already enforces elsewhere.
_CREW_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _outbox_dir() -> Path:
    """Where every crew's merge-notice outbox lives. A function, re-read on
    every call, so a test can repoint it with a plain `monkeypatch.setattr`
    — mirrors `slate.state_root()`'s own reasoning."""
    return Path.home() / ".local" / "state" / "convivy" / "merge-notices"


def _lock_path() -> Path:
    return _outbox_dir() / ".lock"


def _outbox_path(crew: str) -> Path:
    return _outbox_dir() / f"{crew}.jsonl"


def _ensure_dir() -> None:
    root = _outbox_dir()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)


@contextmanager
def _locked() -> Iterator[None]:
    """One exclusive lock for the whole outbox directory — never a per-crew
    lock — because the idempotency check this guards (`_already_queued`)
    reads across every crew's file, not just the one a given call would
    write to. Mirrors `slate._locked`'s own shape."""
    _ensure_dir()
    lp = _lock_path()
    fd = os.open(str(lp), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_pr_crew(repo: str, pr: int) -> dict | None:
    """The seam onto S1's `pr_crew_record.read_pr_crew` — imported here, at
    call time, rather than at module level, so `merge_notice` itself still
    imports cleanly before S1 lands on `main`. A test stubs this function
    directly; it never needs the real module to exist.

    `pr_crew_record` is absent from `main` until S1 lands — ImportError is
    the expected shape of that, caught here and read the same way a missing
    S1 record is: `_resolve_crew` falls back to the registry's repo-owner
    crew. Only ImportError is caught; anything else `pr_crew_record.
    read_pr_crew` itself might raise once S1 lands is not this function's
    to swallow."""
    try:
        import pr_crew_record as PCR
    except ImportError as e:
        print(f"merge_notice: pr_crew_record is not importable yet ({e}); "
              f"falling back to the registry's repo-owner crew for {repo}#{pr}",
              file=sys.stderr)
        return None
    return PCR.read_pr_crew(repo, pr)


def _resolve_crew(repo: str, pr: int) -> tuple[str | None, str]:
    """`(crew, crew_source)` for a merged pull request: S1's own record of
    who opened it (`crew_source="opener"`) when there is one, else the
    registry's repo-owner fallback (`crew_source="repo_owner"`). `(None,
    "")` when neither gives a crew."""
    record = _read_pr_crew(repo, pr)
    crew = record.get("crew") if isinstance(record, dict) else None
    if isinstance(crew, str) and crew:
        return crew, "opener"
    bare = repo.rsplit("/", 1)[-1] if "/" in repo else repo
    crew = projects.crew_for_repo(bare)
    if isinstance(crew, str) and crew:
        return crew, "repo_owner"
    return None, ""


def _crew_registry_entry(crew: str) -> dict[str, Any] | None:
    """The one registry unit naming `crew` — the same `projects.load()` scan
    `_resolve_crew`'s own repo-owner fallback already walks, picked
    deterministically (lowest slug) for the many-to-one case ARCH-426
    allows, where several project slugs share one crew."""
    for slug, u in sorted(projects.load().items()):
        if u.get("crew") == crew:
            return u
    return None


def _opted_out(crew: str) -> bool:
    """Whether `crew`'s registry entry carries `merge_notices: false` —
    absent or `true` leaves notices on."""
    entry = _crew_registry_entry(crew)
    return entry is not None and entry.get("merge_notices") is False


def _valid_repo(repo: Any) -> bool:
    """Whether `repo` is an `owner/name` the project registry lists —
    `projects.registered_repo_github_slug` already refuses a `/`-qualified
    value whose owner the registry does not itself attest to, and (since it
    always returns a `/`-qualified slug for a bare name) refuses a bare
    name here too."""
    return isinstance(repo, str) and bool(repo) and \
        projects.registered_repo_github_slug(repo) == repo


def _valid_pr(pr: Any) -> bool:
    return isinstance(pr, int) and not isinstance(pr, bool) and pr > 0


def _valid_merged_at(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return False
    return dt.tzinfo is not None and dt.utcoffset() == timedelta(0)


def _item_key(repo: str, pr_str: str) -> str | None:
    """The `pr-open` item linked to `repo#pr_str`, through
    `bosun_merge_reconcile.find_pr_open_item` — the same queue client the
    reconcile route already uses, reusing its own merge-reconcile
    credential (`BMR._merge_reconcile_token`) rather than minting a second
    one. `None` when there is no credential, no match, or the Library
    cannot be read — all three are "no item to link", not a reason to drop
    the notice; the item is simply omitted."""
    tok = BMR._merge_reconcile_token()
    if not tok:
        return None
    try:
        return BMR.find_pr_open_item(repo, pr_str, tok=tok)
    except IC.IssueQueueUnavailable as e:
        print(f"merge_notice: could not look up the linked pr-open item for "
              f"{repo}#{pr_str} ({e}); queuing the notice with no item", file=sys.stderr)
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _outbox_files() -> list[Path]:
    try:
        return sorted(_outbox_dir().glob("*.jsonl"))
    except OSError:
        return []


def _read_lines(path: Path) -> list[dict]:
    """Every line of *path* that parses as a JSON object, in order.

    A line that fails to parse, or parses to something other than an
    object, is skipped and logged to stderr rather than failing the whole
    read — one crew's corrupted line must not stop `_already_queued`'s
    cross-crew scan, nor S3's own `queued_notices` read of this file, from
    seeing every other line that is fine."""
    try:
        with open(path) as fh:
            raw_lines = fh.readlines()
    except OSError:
        return []
    out = []
    for lineno, raw in enumerate(raw_lines, start=1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            print(f"merge_notice: {path} line {lineno} is not valid JSON; skipping",
                  file=sys.stderr)
            continue
        if isinstance(rec, dict):
            out.append(rec)
        else:
            print(f"merge_notice: {path} line {lineno} is not a JSON object; skipping",
                  file=sys.stderr)
    return out


def _already_queued(repo: str, pr: int) -> bool:
    """Whether some crew's outbox already carries a notice for `(repo, pr)`
    — checked across EVERY file in the outbox directory, since two racing
    callers can resolve a different crew for the same pull request (S1's
    record landing between the two calls). Must be called under `_locked()`."""
    for path in _outbox_files():
        for rec in _read_lines(path):
            if rec.get("repo") == repo and rec.get("pr") == pr:
                return True
    return False


def _append(crew: str, record: dict) -> None:
    """Append one JSON line to `crew`'s outbox file. Must be called under
    `_locked()` — the exclusive directory lock already held for the
    idempotency check above also makes this append safe with no file-local
    lock of its own."""
    path = _outbox_path(crew)
    line = json.dumps(record, sort_keys=True) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "a") as fh:
        fh.write(line)


# A sentinel for `enqueue_merge_notice`'s `pr_open_item` parameter, distinct
# from `None` — `None` is itself a valid caller-supplied value ("the caller
# already looked, there is no linked item"), so a function default of `None`
# could not tell that apart from "the caller looked up nothing, go look it
# up here".
_NOT_GIVEN = object()


def enqueue_merge_notice(
        repo: str, pr: int, *,
        merge_state: BMR.GitHubMergeState | None = None,
        pr_open_item: str | None | object = _NOT_GIVEN) -> str:
    """Queue one durable notice for a merged pull request, kept for the
    crew that opened it. Idempotent on `(repo, pr)`.

    `merge_state` and `pr_open_item` let a caller that has already made
    these two reads for its own purposes (`bosun_merge_reconcile.
    _process_merge_report`, which confirms the merge on GitHub and looks up
    the `pr-open` item for its own reconcile call before this function ever
    runs) hand them in rather than have this function read them a second
    time. Omitted, this function makes both reads itself, the same as
    `bin/pr-state-capture`'s own call site, which has neither read in hand.

    Returns `"queued"`, `"already_queued"`, `"skipped:opted_out"`, or
    `"dropped:<reason>"` — never raises for a malformed or unresolvable
    input, though a genuine GitHub read failure
    (`bosun_merge_reconcile.GitHubConfirmationError`, when `merge_state` is
    not given and this function makes that read itself) is allowed to
    propagate, since neither caller of this function treats that as a
    validation failure — both wrap this call and log, per their own call
    sites (`bosun_merge_reconcile._process_merge_report`;
    `bin/pr-state-capture`'s `_merge_notice_transition`), not a section of
    this module's own docstring. The crew-registry read touches no Library
    client at all, and the one place `issue_client.IssueQueueUnavailable`
    could arise, the linked-item lookup, catches it inside `_item_key` and
    reads it as "no item to link" (`None`), never propagating it here."""
    if not _valid_repo(repo):
        return "dropped:repo"
    if not _valid_pr(pr):
        return "dropped:pr"

    crew, crew_source = _resolve_crew(repo, pr)
    if not crew:
        return "dropped:no_crew"
    if not _CREW_NAME_RE.match(crew):
        return "dropped:crew"
    if _opted_out(crew):
        return "skipped:opted_out"

    if merge_state is None:
        merge_state = BMR.confirm_merge_on_github(repo, str(pr))
    sha = merge_state.merge_commit_sha
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        return "dropped:sha"
    merged_at = merge_state.merged_at
    if not _valid_merged_at(merged_at):
        return "dropped:merged_at"

    item = _item_key(repo, str(pr)) if pr_open_item is _NOT_GIVEN else pr_open_item
    if item is not None and not _ITEM_KEY_RE.match(item):
        return "dropped:item"

    record = {
        "repo": repo, "pr": pr, "sha": sha, "merged_at": merged_at, "item": item,
        "crew": crew, "crew_source": crew_source, "state": "queued",
        "queued_at": _now_iso(), "delivered_at": None,
    }

    with _locked():
        if _already_queued(repo, pr):
            return "already_queued"
        _append(crew, record)
    return "queued"


# --- S3's reader -------------------------------------------------------


def queued_notices(crew: str) -> list[dict]:
    """Every notice still awaiting delivery on `crew`'s outbox, oldest
    first. Raises `ValueError` for a crew name that does not have the
    registry's own slug shape, the same defence `enqueue_merge_notice`
    applies before it ever builds a path from one."""
    if not _CREW_NAME_RE.match(crew):
        raise ValueError(f"{crew!r} is not a valid crew name")
    with _locked():
        records = _read_lines(_outbox_path(crew))
    return [r for r in records if r.get("state") == "queued"]


# How long a resolved (`delivered`, `collided`, or `unconfirmed`) line
# survives in the outbox before the next full-file rewrite drops it — the
# module docstring's own STORAGE section.
_STALE_AFTER = timedelta(days=30)


def _drop_stale(records: list[dict]) -> list[dict]:
    """`records` with every `delivered`, `collided`, or `unconfirmed` line
    more than `_STALE_AFTER` old removed. A `queued` line is kept whatever
    its age, and a resolved line whose `delivered_at` is missing or
    unparseable is kept too — staleness is additive evidence of age, never
    the default for a line this function cannot date."""
    cutoff = datetime.now(timezone.utc) - _STALE_AFTER
    out = []
    for rec in records:
        if rec.get("state") in ("delivered", "collided", "unconfirmed"):
            ts = rec.get("delivered_at")
            if isinstance(ts, str) and ts:
                try:
                    dt = datetime.fromisoformat(ts)
                except ValueError:
                    dt = None
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt < cutoff:
                        continue
        out.append(rec)
    return out


def _write_crew_file_atomic(crew: str, records: list[dict]) -> None:
    """Rewrite `crew`'s whole outbox file: a temp file in the same
    directory, `os.replace`d into place — mirrors
    `limit_resume.save_state`/`slate._atomic_write`. Must be called under
    `_locked()`."""
    path = _outbox_path(crew)
    data = "".join(json.dumps(r, sort_keys=True) + "\n" for r in records)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.unlink()
    except OSError:
        pass
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def mark_delivered(crew: str, repo: str, pr: int, delivered_at: str) -> None:
    """Mark the notice for `(repo, pr)` on `crew`'s outbox as delivered —
    S3's own write, under the same lock `enqueue_merge_notice` uses, so it
    can never interleave with a concurrent enqueue of a different pull
    request landing on the same crew's file. A no-op when no queued notice
    for `(repo, pr)` exists (already delivered, or never queued); raises
    `ValueError` for the same crew-name-shape reason `queued_notices` does.
    The rewrite this makes also drops any line gone stale, per
    `_drop_stale`."""
    if not _CREW_NAME_RE.match(crew):
        raise ValueError(f"{crew!r} is not a valid crew name")
    with _locked():
        records = _read_lines(_outbox_path(crew))
        changed = False
        for rec in records:
            if rec.get("repo") == repo and rec.get("pr") == pr and rec.get("state") == "queued":
                rec["state"] = "delivered"
                rec["delivered_at"] = delivered_at
                changed = True
        if changed:
            _write_crew_file_atomic(crew, _drop_stale(records))


def mark_collided(crew: str, repo: str, pr: int, collided_at: str) -> None:
    """Mark the notice for `(repo, pr)` on `crew`'s outbox as collided —
    S3's own write when its delivery attempt found other text already in
    the input line, beside `mark_delivered` and under the same lock. A
    no-op when no queued notice for `(repo, pr)` exists; raises
    `ValueError` for the same crew-name-shape reason `queued_notices` does.
    Stamps `delivered_at` with `collided_at`, the same field
    `mark_delivered` writes, since that is the timestamp `_drop_stale`
    reads to age a resolved line whichever way it resolved. The rewrite
    this makes also drops any line gone stale, per `_drop_stale`."""
    if not _CREW_NAME_RE.match(crew):
        raise ValueError(f"{crew!r} is not a valid crew name")
    with _locked():
        records = _read_lines(_outbox_path(crew))
        changed = False
        for rec in records:
            if rec.get("repo") == repo and rec.get("pr") == pr and rec.get("state") == "queued":
                rec["state"] = "collided"
                rec["delivered_at"] = collided_at
                changed = True
        if changed:
            _write_crew_file_atomic(crew, _drop_stale(records))


def mark_unconfirmed(crew: str, repo: str, pr: int, at: str) -> None:
    """Mark the notice for `(repo, pr)` on `crew`'s outbox as unconfirmed —
    S3's own write when its paste and Enter went out but
    `session_input.await_delivery` never found them landing in the
    transcript, beside `mark_delivered` and `mark_collided` and under the
    same lock. Terminal, the same as `mark_collided`: an unconfirmed send is
    never retried. A no-op when no queued notice for `(repo, pr)` exists;
    raises `ValueError` for the same crew-name-shape reason `queued_notices`
    does. Stamps `delivered_at` with `at`, the same field `mark_delivered`
    and `mark_collided` write, since that is the timestamp `_drop_stale`
    reads to age a resolved line whichever way it resolved. The rewrite
    this makes also drops any line gone stale, per `_drop_stale`."""
    if not _CREW_NAME_RE.match(crew):
        raise ValueError(f"{crew!r} is not a valid crew name")
    with _locked():
        records = _read_lines(_outbox_path(crew))
        changed = False
        for rec in records:
            if rec.get("repo") == repo and rec.get("pr") == pr and rec.get("state") == "queued":
                rec["state"] = "unconfirmed"
                rec["delivered_at"] = at
                changed = True
        if changed:
            _write_crew_file_atomic(crew, _drop_stale(records))
