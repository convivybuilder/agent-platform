"""merge_notice — slice S2 of the merge-notice plan (convivy/knowledge#1269,
projects/platform/specs/merge-notice-plan.md).

Every test stubs S1's interface (`merge_notice._read_pr_crew`, the seam onto
`pr_crew_record.read_pr_crew` — that module does not exist on `main` yet),
the GitHub read (`bosun_merge_reconcile.confirm_merge_on_github`'s own
primitives, via `github_app`, the same way `test_bosun_merge_reconcile.py`
does), and the Library (`issue_client.list_issues_by_state`). Every outbox
lives under its own `tmp_path`, via `monkeypatch.setattr(MN, "_outbox_dir",
...)`, never the operator's real `~/.local/state/convivy/merge-notices/`.
Every repo, crew and item id is synthetic.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import bosun_merge_reconcile as BMR
import merge_notice as MN
import projects

REPO = "synthetic-org/fleet-repo"
OTHER_REPO = "synthetic-org/other-repo"
NO_CREW_REPO = "synthetic-org2/no-crew-repo"
UNREGISTERED_REPO = "unknown-org/unknown-repo"
PR = 42
COMMIT = "a" * 40
ITEM_KEY = "issue_" + "A" * 26

# Captured at collection time, before the autouse `_no_s1_record` fixture
# ever replaces `MN._read_pr_crew` with a stub — the real function, for the
# one test below that needs to exercise its own ImportError handling rather
# than a test double's.
_REAL_READ_PR_CREW = MN._read_pr_crew


@pytest.fixture(autouse=True)
def _registry(tmp_path, monkeypatch):
    """A small synthetic registry naming nothing a real Convivy crew answers
    to: `fleet-repo`/`other-repo` under GitHub owner `synthetic-org`, owned
    by crew `fleet-crew`; `no-crew-repo` under `synthetic-org2`, with no
    crew recorded at all (`"crew": None`) — the `dropped:no_crew` fixture."""
    registry = {
        "fleet": {
            "class": "project", "display": "Fleet", "owner": "test-owner",
            "home_dir": "<root>/fleet", "dirs": [], "crew": "fleet-crew",
            "lifecycle": "active", "products": [], "kb": "local",
            "repos": ["fleet-repo", "other-repo"], "aliases": [],
            "github_owner": "synthetic-org",
        },
        "no-crew-project": {
            "class": "project", "display": "No Crew Project", "owner": "test-owner",
            "home_dir": "<root>/no-crew-project", "dirs": [], "crew": None,
            "lifecycle": "active", "products": [], "kb": "local",
            "repos": ["no-crew-repo"], "aliases": [],
            "github_owner": "synthetic-org2",
        },
    }
    p = tmp_path / "synthetic-projects.json"
    p.write_text(json.dumps(registry))
    monkeypatch.setattr(projects, "PROJECTS_JSON", p)
    projects._load_raw.cache_clear()
    yield
    projects._load_raw.cache_clear()


@pytest.fixture(autouse=True)
def _outbox(tmp_path, monkeypatch):
    """Every test's outbox lives under its own `tmp_path`, never the
    operator's real one."""
    outbox = tmp_path / "merge-notices"
    monkeypatch.setattr(MN, "_outbox_dir", lambda: outbox)
    return outbox


@pytest.fixture(autouse=True)
def _no_s1_record(monkeypatch):
    """Every test defaults to S1 carrying no record for this pull request
    (the common, "S1 not merged yet" case) — a test exercising the opener
    path overrides this with its own `monkeypatch.setattr`."""
    monkeypatch.setattr(MN, "_read_pr_crew", lambda repo, pr: None)


@pytest.fixture(autouse=True)
def _no_linked_item(monkeypatch):
    """Every test defaults to no `pr-open` item linked to this pull request
    (`BMR._merge_reconcile_token` absent, so `_item_key` never even reaches
    the Library) — a test exercising the item-linking path overrides this
    with its own token file and `IC.list_issues_by_state` stub."""
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", Path("/does/not/exist"))


@pytest.fixture
def pr_state_capture_module():
    """`bin/pr-state-capture`'s own load, for `_merge_notice_transition` —
    private to this file, never `tests/conftest.py`'s session-scoped
    `pr_state_capture` fixture. This file sorts ahead of
    `test_optional_picker_reader.py`, which re-execs `session_state.py`
    in-process once per test (its own `signal_client`-eviction seam) and so
    replaces `sys.modules["signal_client"]` several times over. Consuming
    the shared fixture here would make it build FIRST (before that file's
    tests run), binding its `SC` to a `signal_client` that eviction then
    discards — stale for the rest of the session, including inside
    `test_pr_state_capture.py`'s own 429/token tests (CI on PR #1186 round
    1). A private, freshly-loaded module here never contends with the
    shared fixture's build order."""
    path = Path(__file__).resolve().parent.parent / "bin" / "pr-state-capture"
    loader = importlib.machinery.SourceFileLoader(
        "pr_state_capture_for_merge_notice_tests", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _stub_merge(monkeypatch, *, merged=True, merge_commit_sha=COMMIT,
                merged_at="2026-11-08T00:00:00Z"):
    """Stubs `bosun_merge_reconcile.confirm_merge_on_github` directly —
    `enqueue_merge_notice` reuses that function rather than minting its own
    GitHub client, so stubbing the function itself (not its own
    `github_app` primitives) is the direct seam for this module's tests."""
    monkeypatch.setattr(
        BMR, "confirm_merge_on_github",
        lambda repo, pr_number: BMR.GitHubMergeState(
            merged=merged, merge_commit_sha=merge_commit_sha, merged_at=merged_at))


def _outbox_lines(outbox: Path) -> list[dict]:
    out = []
    for path in sorted(outbox.glob("*.jsonl")):
        for line in path.read_text().splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _write_raw_line(outbox: Path, crew: str, record: dict) -> None:
    """Appends `record` to `crew`'s outbox file verbatim, bypassing
    `enqueue_merge_notice`'s own validation — for a test that needs to
    plant a line with a specific `state`/`delivered_at` the normal path
    would never produce on its own (an already-resolved line of a chosen
    age)."""
    outbox.mkdir(parents=True, exist_ok=True)
    path = outbox / f"{crew}.jsonl"
    with open(path, "a") as fh:
        fh.write(json.dumps(record) + "\n")


def _iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


# --- the happy path: a confirmed merge with a registry-owner crew -------


def test_a_confirmed_merge_is_queued_for_the_repo_owner_crew(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    result = MN.enqueue_merge_notice(REPO, PR)
    assert result == "queued"
    lines = _outbox_lines(_outbox)
    assert len(lines) == 1
    rec = lines[0]
    assert rec["repo"] == REPO
    assert rec["pr"] == PR
    assert rec["sha"] == COMMIT
    assert rec["merged_at"] == "2026-11-08T00:00:00Z"
    assert rec["item"] is None
    assert rec["crew"] == "fleet-crew"
    assert rec["crew_source"] == "repo_owner"
    assert rec["state"] == "queued"
    assert rec["delivered_at"] is None
    assert (_outbox / "fleet-crew.jsonl").exists()


def test_an_s1_record_wins_over_the_repo_owner_fallback(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    monkeypatch.setattr(MN, "_read_pr_crew", lambda repo, pr: {
        "repo": repo, "pr": pr, "crew": "opener-crew", "run_id": "run-1",
        "opened_at": "2026-11-09T00:00:00Z", "source": "spawn",
    })
    result = MN.enqueue_merge_notice(REPO, PR)
    assert result == "queued"
    rec = _outbox_lines(_outbox)[0]
    assert rec["crew"] == "opener-crew"
    assert rec["crew_source"] == "opener"
    assert (_outbox / "opener-crew.jsonl").exists()


def test_the_outbox_directory_and_its_files_carry_the_documented_permissions(
        monkeypatch, _outbox):
    """The module docstring's own STORAGE section: the outbox directory is
    0700, and every file inside it — a crew's `.jsonl` outbox and the
    `.lock` file the cross-crew idempotency check locks — is 0600."""
    _stub_merge(monkeypatch)
    MN.enqueue_merge_notice(REPO, PR)

    assert stat.S_IMODE(os.stat(_outbox).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(_outbox / "fleet-crew.jsonl").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(_outbox / ".lock").st_mode) == 0o600


# --- idempotency ----------------------------------------------------------


def test_enqueue_is_idempotent_on_repo_and_pr(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    first = MN.enqueue_merge_notice(REPO, PR)
    second = MN.enqueue_merge_notice(REPO, PR)
    assert first == "queued"
    assert second == "already_queued"
    assert len(_outbox_lines(_outbox)) == 1


def test_two_racing_callers_for_the_same_pr_produce_exactly_one_line(
        monkeypatch, _outbox, tmp_path):
    """Models the two real call sites — `bosun_merge_reconcile`'s own
    post-merge route and `bin/pr-state-capture`'s MERGED-transition
    detector — both calling `enqueue_merge_notice` for the SAME merged pull
    request, from what in production are two different racing processes:
    the shared outbox lock and the cross-crew idempotency scan are what
    make the two produce exactly one line between them."""
    _stub_merge(monkeypatch)

    from_bosun = MN.enqueue_merge_notice(REPO, PR)
    from_pr_state_capture = MN.enqueue_merge_notice(REPO, PR)

    assert sorted([from_bosun, from_pr_state_capture]) == ["already_queued", "queued"]
    assert len(_outbox_lines(_outbox)) == 1


def test_two_racing_callers_resolving_different_crews_for_the_same_pr_produce_exactly_one_line(
        monkeypatch, _outbox):
    """`test_two_racing_callers_for_the_same_pr_produce_exactly_one_line` above
    covers two callers that resolve the SAME crew, which would pass even if
    `_already_queued` scanned only that one crew's own file. Here S1's record
    lands between the two calls, so the first call falls back to the
    repo-owner crew and the second resolves a different, opener crew for the
    very same pull request — the cross-crew idempotency scan is what still
    produces exactly one line, across both crews' outboxes."""
    _stub_merge(monkeypatch)
    calls = {"n": 0}

    def flaky_read_pr_crew(repo, pr):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return {"repo": repo, "pr": pr, "crew": "opener-crew", "run_id": "run-1",
                "opened_at": "2026-11-09T00:00:00Z", "source": "spawn"}

    monkeypatch.setattr(MN, "_read_pr_crew", flaky_read_pr_crew)

    first = MN.enqueue_merge_notice(REPO, PR)
    second = MN.enqueue_merge_notice(REPO, PR)

    assert sorted([first, second]) == ["already_queued", "queued"]
    assert len(_outbox_lines(_outbox)) == 1
    assert (_outbox / "fleet-crew.jsonl").exists()
    assert not (_outbox / "opener-crew.jsonl").exists()


# --- validation: each malformed field drops the notice and writes nothing -


def test_an_unregistered_repo_is_dropped(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    assert MN.enqueue_merge_notice(UNREGISTERED_REPO, PR) == "dropped:repo"
    assert _outbox_lines(_outbox) == []


def test_a_bare_repo_name_is_dropped(monkeypatch, _outbox):
    """`enqueue_merge_notice` takes `owner/repo`, the same shape every real
    caller already confirms a merge against — a bare name (no `/`) is
    refused rather than silently resolved to some default owner."""
    _stub_merge(monkeypatch)
    assert MN.enqueue_merge_notice("fleet-repo", PR) == "dropped:repo"
    assert _outbox_lines(_outbox) == []


@pytest.mark.parametrize("bad_pr", [0, -1, "7", True, 3.5, None])
def test_a_non_positive_or_non_int_pr_is_dropped(monkeypatch, _outbox, bad_pr):
    _stub_merge(monkeypatch)
    assert MN.enqueue_merge_notice(REPO, bad_pr) == "dropped:pr"
    assert _outbox_lines(_outbox) == []


def test_a_short_merge_commit_sha_is_dropped(monkeypatch, _outbox):
    _stub_merge(monkeypatch, merge_commit_sha="too-short")
    assert MN.enqueue_merge_notice(REPO, PR) == "dropped:sha"
    assert _outbox_lines(_outbox) == []


def test_an_uppercase_merge_commit_sha_is_dropped(monkeypatch, _outbox):
    _stub_merge(monkeypatch, merge_commit_sha="A" * 40)
    assert MN.enqueue_merge_notice(REPO, PR) == "dropped:sha"
    assert _outbox_lines(_outbox) == []


def test_a_merge_with_no_commit_sha_at_all_is_dropped(monkeypatch, _outbox):
    """A GitHub answer that is not actually merged (`merge_commit_sha=None`)
    is caught by the same `sha` validation, rather than this module trusting
    a caller that got here despite GitHub saying otherwise."""
    _stub_merge(monkeypatch, merged=False, merge_commit_sha=None)
    assert MN.enqueue_merge_notice(REPO, PR) == "dropped:sha"
    assert _outbox_lines(_outbox) == []


@pytest.mark.parametrize("bad_merged_at", [
    "not a timestamp", "2026-11-08T00:00:00", "2026-11-08T00:00:00-07:00",
    "", None, 1762560000,
])
def test_a_malformed_merged_at_is_dropped(monkeypatch, _outbox, bad_merged_at):
    _stub_merge(monkeypatch, merged_at=bad_merged_at)
    assert MN.enqueue_merge_notice(REPO, PR) == "dropped:merged_at"
    assert _outbox_lines(_outbox) == []


def test_a_malformed_linked_item_key_is_dropped(monkeypatch, _outbox, tmp_path):
    _stub_merge(monkeypatch)
    token_path = tmp_path / "bosun-merge-reconcile-token"
    token_path.write_text("tok-123\n")
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", token_path)
    monkeypatch.setattr(
        BMR.IC, "list_issues_by_state",
        lambda state, tok=None: [{"id": "not-a-valid-item-id",
                                  "pr_repo": REPO, "pr": str(PR)}])
    assert MN.enqueue_merge_notice(REPO, PR) == "dropped:item"
    assert _outbox_lines(_outbox) == []


def test_a_wellformed_linked_item_key_is_carried_onto_the_notice(monkeypatch, _outbox, tmp_path):
    _stub_merge(monkeypatch)
    token_path = tmp_path / "bosun-merge-reconcile-token"
    token_path.write_text("tok-123\n")
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", token_path)
    monkeypatch.setattr(
        BMR.IC, "list_issues_by_state",
        lambda state, tok=None: [{"id": ITEM_KEY, "pr_repo": REPO, "pr": str(PR)}])
    assert MN.enqueue_merge_notice(REPO, PR) == "queued"
    assert _outbox_lines(_outbox)[0]["item"] == ITEM_KEY


def test_no_record_from_s1_falls_back_to_the_repo_owner_with_crew_source_repo_owner(
        monkeypatch, _outbox):
    """`_read_pr_crew` returning `None` (S1 carries nothing for this pull
    request — the default fixture state) falls back to
    `projects.crew_for_repo`, marked `crew_source: "repo_owner"` rather than
    `"opener"`."""
    _stub_merge(monkeypatch)
    assert MN.enqueue_merge_notice(REPO, PR) == "queued"
    rec = _outbox_lines(_outbox)[0]
    assert rec["crew_source"] == "repo_owner"
    assert rec["crew"] == "fleet-crew"


def test_s1_absent_from_main_falls_back_to_the_repo_owner_instead_of_raising(
        monkeypatch, _outbox):
    """Before S1 lands, `import pr_crew_record` inside `_read_pr_crew` raises
    ImportError — this restores the REAL `_read_pr_crew` (the autouse
    `_no_s1_record` fixture otherwise stubs it with a lambda that never
    imports anything) and hides the module from `sys.modules` to force that
    ImportError, proving `enqueue_merge_notice` still queues a notice under
    the repo-owner fallback rather than letting the ImportError escape
    (round 1 of #1186, security-reviewer finding: an unguarded import meant
    every enqueue_merge_notice call raised before S1 merged, and both real
    callers caught and logged that, so no merge notice was ever queued)."""
    monkeypatch.setattr(MN, "_read_pr_crew", _REAL_READ_PR_CREW)
    monkeypatch.setitem(sys.modules, "pr_crew_record", None)
    _stub_merge(monkeypatch)

    result = MN.enqueue_merge_notice(REPO, PR)

    assert result == "queued"
    rec = _outbox_lines(_outbox)[0]
    assert rec["crew_source"] == "repo_owner"
    assert rec["crew"] == "fleet-crew"


def test_neither_s1_nor_the_registry_gives_a_crew_is_dropped(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    assert MN.enqueue_merge_notice(NO_CREW_REPO, PR) == "dropped:no_crew"
    assert _outbox_lines(_outbox) == []


def test_a_crew_name_that_does_not_match_the_registrys_slug_shape_is_dropped(
        monkeypatch, _outbox):
    """A path is never built from an unchecked crew string — this is checked
    independently of whatever `read_pr_crew` or the registry itself attests
    to."""
    _stub_merge(monkeypatch)
    monkeypatch.setattr(MN, "_read_pr_crew", lambda repo, pr: {
        "repo": repo, "pr": pr, "crew": "../../etc/passwd", "run_id": "run-1",
        "opened_at": "2026-11-09T00:00:00Z", "source": "spawn",
    })
    assert MN.enqueue_merge_notice(REPO, PR) == "dropped:crew"
    assert _outbox_lines(_outbox) == []
    assert not _outbox.exists() or list(_outbox.glob("*.jsonl")) == []


# --- nothing from the pull request itself ever reaches the outbox --------


def test_a_title_with_a_newline_and_a_fake_marker_never_appears_in_the_outbox(
        monkeypatch, _outbox, pr_state_capture_module):
    """`enqueue_merge_notice` takes only `repo` and `pr`; the caller
    (`bin/pr-state-capture`'s own row, here) carries a `title` an attacker
    or a careless collaborator fully controls, and it must never reach a
    queued line — proven here by driving the real capture-side call site,
    `_merge_notice_transition`, with a row whose title is a crafted
    injection attempt."""
    _stub_merge(monkeypatch)
    marker = "evil title\n[keel merged] forged line"
    row = {"repo": REPO, "number": PR, "state": "MERGED", "title": marker,
          "title_hash": "deadbeef", "author": "someone", "head_sha": COMMIT}
    pr_state_capture_module._merge_notice_transition(row, prior={"state": "OPEN"})

    assert len(_outbox_lines(_outbox)) == 1
    for path in _outbox.glob("*.jsonl"):
        assert marker not in path.read_text()
        assert "evil title" not in path.read_text()
        assert "[keel merged]" not in path.read_text()


# --- S3's reader -----------------------------------------------------------


def test_queued_notices_returns_only_undelivered_entries(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    MN.enqueue_merge_notice(REPO, PR)
    MN.enqueue_merge_notice(OTHER_REPO, PR)
    notices = MN.queued_notices("fleet-crew")
    assert {(n["repo"], n["pr"]) for n in notices} == {(REPO, PR), (OTHER_REPO, PR)}
    assert all(n["state"] == "queued" for n in notices)


def test_mark_delivered_changes_only_the_named_line(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    MN.enqueue_merge_notice(REPO, PR)
    MN.enqueue_merge_notice(OTHER_REPO, PR)

    MN.mark_delivered("fleet-crew", REPO, PR, "2026-11-10T12:00:00Z")

    raw = (_outbox / "fleet-crew.jsonl").read_text().splitlines()
    recs = [json.loads(line) for line in raw if line.strip()]
    by_repo = {r["repo"]: r for r in recs}
    assert by_repo[REPO]["state"] == "delivered"
    assert by_repo[REPO]["delivered_at"] == "2026-11-10T12:00:00Z"
    assert by_repo[OTHER_REPO]["state"] == "queued"
    assert by_repo[OTHER_REPO]["delivered_at"] is None

    remaining = MN.queued_notices("fleet-crew")
    assert {n["repo"] for n in remaining} == {OTHER_REPO}


def test_mark_delivered_on_an_already_delivered_or_unknown_pr_is_a_no_op(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    MN.enqueue_merge_notice(REPO, PR)
    before = (_outbox / "fleet-crew.jsonl").read_text()
    MN.mark_delivered("fleet-crew", REPO, 999, "2026-11-10T12:00:00Z")  # no such pr here
    after = (_outbox / "fleet-crew.jsonl").read_text()
    assert before == after


def test_queued_notices_and_mark_delivered_refuse_a_malformed_crew_name(monkeypatch, _outbox):
    with pytest.raises(ValueError):
        MN.queued_notices("../../etc/passwd")
    with pytest.raises(ValueError):
        MN.mark_delivered("../../etc/passwd", REPO, PR, "2026-11-10T12:00:00Z")
    assert not _outbox.exists() or list(_outbox.glob("*.jsonl")) == []


# --- enqueue failures are logged and never fail the caller ---------------


def test_an_enqueue_failure_is_logged_and_does_not_fail_the_merge_report(
        monkeypatch, capsys, tmp_path):
    """`bosun_merge_reconcile`'s own call site: an exception out of
    `enqueue_merge_notice` (here, `MN.enqueue_merge_notice` itself raising)
    must not turn a successful reconcile into a failure."""
    token_path = tmp_path / "bosun-merge-reconcile-token"
    token_path.write_text("tok-123\n")
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", token_path)

    import github_app as GA
    monkeypatch.setattr(GA, "installed_app",
                        lambda: GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug="t"))
    monkeypatch.setattr(GA, "key_problem", lambda *a, **k: None)
    monkeypatch.setattr(GA, "app_jwt", lambda *a, **k: "jwt.x.y")
    monkeypatch.setattr(GA, "installation_for_owner", lambda *a, **k: {"id": 999})
    monkeypatch.setattr(GA, "installation_token", lambda *a, **k: "ghs_x")
    monkeypatch.setattr(
        GA, "request",
        lambda *a, **k: (200, {"merged": True, "merge_commit_sha": COMMIT,
                               "merged_at": "2026-11-08T00:00:00Z",
                               "merged_by": {"login": "octocat"}}))

    monkeypatch.setattr(
        BMR.IC, "list_issues_by_state",
        lambda state, tok=None: [{"id": "issue_X", "pr_repo": REPO, "pr": str(PR),
                                  "state": "pr-open"}])
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "ok", "item": {"id": "issue_X", "state": "fixed"}})
    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup", lambda **kw: None)
    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course", lambda **kw: None)

    def boom(repo, pr, **kw):
        raise RuntimeError("enqueue_merge_notice exploded")
    monkeypatch.setattr(BMR.MN, "enqueue_merge_notice", boom)

    res = BMR.process_merge_report({"repo": REPO, "pr": str(PR), "merge_commit_sha": COMMIT})

    assert res.ok is True
    assert res.reason == "reconciled"
    err = capsys.readouterr().err
    assert "enqueue_merge_notice exploded" in err


def test_an_enqueue_failure_is_logged_and_does_not_fail_the_capture_pass(
        monkeypatch, capsys, pr_state_capture_module):
    def boom(repo, pr):
        raise RuntimeError("enqueue_merge_notice exploded")
    monkeypatch.setattr(pr_state_capture_module.MN, "enqueue_merge_notice", boom)

    row = {"repo": REPO, "number": PR, "state": "MERGED"}
    pr_state_capture_module._merge_notice_transition(row, prior={"state": "OPEN"})  # must not raise

    err = capsys.readouterr().err
    assert "enqueue_merge_notice exploded" in err


def test_the_first_sight_of_an_already_merged_pr_does_not_queue_a_notice(
        monkeypatch, _outbox, pr_state_capture_module):
    """No prior delivered-state record at all (`prior is None`) must never
    queue a notice — a wiped `STATE_DIR` must not re-notify every historical
    merge in a captured repo on the next pass."""
    _stub_merge(monkeypatch)
    row = {"repo": REPO, "number": PR, "state": "MERGED"}
    pr_state_capture_module._merge_notice_transition(row, prior=None)
    assert _outbox_lines(_outbox) == []


def test_a_dropped_notice_is_logged_and_does_not_fail_the_capture_pass(
        monkeypatch, capsys, pr_state_capture_module, _outbox):
    row = {"repo": UNREGISTERED_REPO, "number": PR, "state": "MERGED"}
    pr_state_capture_module._merge_notice_transition(row, prior={"state": "OPEN"})  # must not raise
    err = capsys.readouterr().err
    assert "dropped:repo" in err
    assert _outbox_lines(_outbox) == []


# --- the registry's opt-out field -----------------------------------------


def test_an_opted_out_crew_gets_no_line(monkeypatch, _outbox, tmp_path):
    """A crew whose registry entry carries `merge_notices: false` gets no
    notice, and `enqueue_merge_notice` returns `skipped:opted_out` before
    either the GitHub or the Library read runs — `confirm_merge_on_github`
    is deliberately left unstubbed, so this fails against code that
    reaches it anyway."""
    registry = {
        "fleet": {
            "class": "project", "display": "Fleet", "owner": "test-owner",
            "home_dir": "<root>/fleet", "dirs": [], "crew": "fleet-crew",
            "lifecycle": "active", "products": [], "kb": "local",
            "repos": ["fleet-repo", "other-repo"], "aliases": [],
            "github_owner": "synthetic-org", "merge_notices": False,
        },
    }
    p = tmp_path / "opted-out-projects.json"
    p.write_text(json.dumps(registry))
    monkeypatch.setattr(projects, "PROJECTS_JSON", p)
    projects._load_raw.cache_clear()

    assert MN.enqueue_merge_notice(REPO, PR) == "skipped:opted_out"
    assert _outbox_lines(_outbox) == []


def test_an_absent_merge_notices_field_still_enqueues(monkeypatch, _outbox):
    """The default fixture registry (`_registry`) carries no
    `merge_notices` field at all on the `fleet` unit; absent means
    notices stay on."""
    assert projects.get("fleet").get("merge_notices") is None  # the fixture's own shape
    _stub_merge(monkeypatch)
    assert MN.enqueue_merge_notice(REPO, PR) == "queued"
    assert len(_outbox_lines(_outbox)) == 1


# --- mark_collided ----------------------------------------------------------


def test_mark_collided_sets_the_state(monkeypatch, _outbox):
    _stub_merge(monkeypatch)
    MN.enqueue_merge_notice(REPO, PR)

    MN.mark_collided("fleet-crew", REPO, PR, "2026-11-10T12:30:00Z")

    raw = (_outbox / "fleet-crew.jsonl").read_text().splitlines()
    recs = [json.loads(line) for line in raw if line.strip()]
    rec = recs[0]
    assert rec["state"] == "collided"
    assert rec["delivered_at"] == "2026-11-10T12:30:00Z"
    assert MN.queued_notices("fleet-crew") == []


# --- mark_unconfirmed --------------------------------------------------------


def test_mark_unconfirmed_sets_the_state(monkeypatch, _outbox):
    """A send whose transcript confirmation never lands is terminal, the
    same as `mark_collided` — round 2 of #1194, reviewer and
    security-reviewer finding: a notice left `queued` after an unconfirmed
    send was re-pasted and re-submitted on every later pass."""
    _stub_merge(monkeypatch)
    MN.enqueue_merge_notice(REPO, PR)

    MN.mark_unconfirmed("fleet-crew", REPO, PR, "2026-11-10T12:30:00Z")

    raw = (_outbox / "fleet-crew.jsonl").read_text().splitlines()
    recs = [json.loads(line) for line in raw if line.strip()]
    rec = recs[0]
    assert rec["state"] == "unconfirmed"
    assert rec["delivered_at"] == "2026-11-10T12:30:00Z"
    assert MN.queued_notices("fleet-crew") == []


def test_enqueue_on_a_pr_already_marked_unconfirmed_writes_nothing(monkeypatch, _outbox):
    """The cross-crew idempotency scan (`_already_queued`) does not filter
    by `state`, so a line already resolved `unconfirmed` blocks a fresh
    enqueue for the same `(repo, pr)` exactly as a `queued` or `delivered`
    line would — the same merge is never enqueued again."""
    _stub_merge(monkeypatch)
    MN.enqueue_merge_notice(REPO, PR)
    MN.mark_unconfirmed("fleet-crew", REPO, PR, "2026-11-10T12:30:00Z")

    result = MN.enqueue_merge_notice(REPO, PR)

    assert result == "already_queued"
    assert len(_outbox_lines(_outbox)) == 1
    assert _outbox_lines(_outbox)[0]["state"] == "unconfirmed"


# --- the 30-day prune --------------------------------------------------


def test_stale_resolved_lines_are_dropped_on_the_next_rewrite(monkeypatch, _outbox):
    """`mark_delivered`/`mark_collided` rewrite the whole file they touch;
    that rewrite drops a `delivered` or `collided` line more than 30 days
    old, keeps one younger than 30 days, and never drops a `queued` line
    regardless of its age."""
    now = datetime.now(timezone.utc)
    old = _iso(now - timedelta(days=31))
    recent = _iso(now - timedelta(days=1))

    _write_raw_line(_outbox, "fleet-crew", {
        "repo": REPO, "pr": 101, "sha": COMMIT, "merged_at": old, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "queued",
        "queued_at": old, "delivered_at": None,
    })
    _write_raw_line(_outbox, "fleet-crew", {
        "repo": REPO, "pr": 102, "sha": COMMIT, "merged_at": old, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "delivered",
        "queued_at": old, "delivered_at": old,
    })
    _write_raw_line(_outbox, "fleet-crew", {
        "repo": REPO, "pr": 103, "sha": COMMIT, "merged_at": recent, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "delivered",
        "queued_at": recent, "delivered_at": recent,
    })
    _write_raw_line(_outbox, "fleet-crew", {
        "repo": REPO, "pr": 104, "sha": COMMIT, "merged_at": old, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "collided",
        "queued_at": old, "delivered_at": old,
    })
    _write_raw_line(_outbox, "fleet-crew", {
        "repo": OTHER_REPO, "pr": 105, "sha": COMMIT, "merged_at": recent, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "queued",
        "queued_at": recent, "delivered_at": None,
    })

    MN.mark_delivered("fleet-crew", OTHER_REPO, 105, recent)

    remaining = {r["pr"]: r for r in _outbox_lines(_outbox)}
    assert set(remaining) == {101, 103, 105}
    assert remaining[101]["state"] == "queued"
    assert remaining[103]["state"] == "delivered"
    assert remaining[105]["state"] == "delivered"


def test_stale_unconfirmed_lines_are_dropped_on_the_next_rewrite(monkeypatch, _outbox):
    """An `unconfirmed` line more than 30 days old is dropped on the next
    full-file rewrite, the same as a stale `delivered` or `collided` line; a
    newer one is kept."""
    now = datetime.now(timezone.utc)
    old = _iso(now - timedelta(days=31))
    recent = _iso(now - timedelta(days=1))

    _write_raw_line(_outbox, "fleet-crew", {
        "repo": REPO, "pr": 201, "sha": COMMIT, "merged_at": old, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "unconfirmed",
        "queued_at": old, "delivered_at": old,
    })
    _write_raw_line(_outbox, "fleet-crew", {
        "repo": OTHER_REPO, "pr": 202, "sha": COMMIT, "merged_at": recent, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "unconfirmed",
        "queued_at": recent, "delivered_at": recent,
    })
    _write_raw_line(_outbox, "fleet-crew", {
        "repo": REPO, "pr": 203, "sha": COMMIT, "merged_at": recent, "item": None,
        "crew": "fleet-crew", "crew_source": "repo_owner", "state": "queued",
        "queued_at": recent, "delivered_at": None,
    })

    MN.mark_delivered("fleet-crew", REPO, 203, recent)

    remaining = {r["pr"]: r for r in _outbox_lines(_outbox)}
    assert set(remaining) == {202, 203}
    assert remaining[202]["state"] == "unconfirmed"
    assert remaining[203]["state"] == "delivered"
