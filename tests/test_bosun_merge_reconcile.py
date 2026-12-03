"""bosun_merge_reconcile — the Bosun's post-merge route (E5·2,
issue_01M174AX9K2H8QDSYD3A8STB2A; platform/contracts/library-protocol
§6.9).

Every test here stubs GitHub (`github_app`'s own primitives) and the
Library (`issue_client.list_issues_by_state`/`issue_client.merge_reconcile`)
directly — never a real network call, and never the real credential files
this module reads (`MERGE_RECONCILE_TOKEN_PATH` is monkeypatched to a
`tmp_path` file in every test that needs one present). Repository names are
synthetic (`example-org/example-repo`), never a real convivy repository —
this wire carries no org pin (see `bosun_merge_reconcile._REPO_RE`'s own
docstring note), unlike `bin/issue-pr-reconcile`'s convivy-only pattern.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import bosun_merge_reconcile as BMR
import github_app as GA

REPO = "example-org/example-repo"
PR = "7"
COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40


def _pr_open_item(item_id="issue_X", repo=REPO, pr=PR):
    return {"id": item_id, "state": "pr-open", "pr_repo": repo, "pr": pr,
            "pr_url": f"https://github.com/{repo}/pull/{pr}"}


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    path = tmp_path / "bosun-merge-reconcile-token"
    path.write_text("tok-123\n")
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", path)
    return path


def _stub_github(monkeypatch, *, merged=True, merge_commit_sha=COMMIT,
                 merged_at="2026-11-08T00:00:00Z", merged_by="octocat",
                 pr_code=200, head_sha=None):
    """Stubs every github_app primitive confirm_merge_on_github calls,
    short of the final GET itself: installed_app/key_problem/app_jwt/
    installation_for_owner/installation_token are faked identically to
    bin/pr-state-capture's own tests, and the pull-request GET is answered
    by `GA.request` returning the (status, payload) shape that function
    already returns on a real call.

    `head_sha`, when given, is put at `payload["head"]["sha"]` — the shape
    `confirm_merge_on_github` reads its own `head_sha` field from. Left out
    by default, so a test that never asks for one exercises the payload
    GitHub sends on a PR this function has no reason to read a head from
    (the shape `_COMMIT_SHA_RE`'s own callers never construct)."""
    monkeypatch.setattr(GA, "installed_app",
                        lambda: GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug="test-app"))
    monkeypatch.setattr(GA, "key_problem", lambda *a, **k: None)
    monkeypatch.setattr(GA, "app_jwt", lambda *a, **k: "jwt.x.y")
    monkeypatch.setattr(GA, "installation_for_owner", lambda *a, **k: {"id": 999})
    monkeypatch.setattr(GA, "installation_token", lambda *a, **k: "ghs_x")

    payload = {"merged": merged}
    if merged:
        payload.update({"merge_commit_sha": merge_commit_sha, "merged_at": merged_at,
                        "merged_by": {"login": merged_by}})
    if head_sha is not None:
        payload["head"] = {"sha": head_sha}

    captured = {}

    def fake_request(method, url, bearer, body, opener=None):
        captured["method"] = method
        captured["url"] = url
        captured["bearer"] = bearer
        return pr_code, payload

    monkeypatch.setattr(GA, "request", fake_request)
    return captured


# --- validate_report ---------------------------------------------------


def test_validate_report_accepts_the_documented_shape():
    report, err = BMR.validate_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})
    assert err is None
    assert report == {"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT}


def test_validate_report_accepts_an_integer_pr():
    report, err = BMR.validate_report({"repo": REPO, "pr": 7, "merge_commit_sha": COMMIT})
    assert err is None
    assert report["pr"] == "7"


@pytest.mark.parametrize("body", [
    {}, None, "not a dict", 7,
    {"repo": REPO, "pr": PR},  # missing merge_commit_sha
    {"repo": "not-a-repo", "pr": PR, "merge_commit_sha": COMMIT},
    {"repo": REPO, "pr": "not-a-number", "merge_commit_sha": COMMIT},
    {"repo": REPO, "pr": True, "merge_commit_sha": COMMIT},  # bool is not a pr number
    {"repo": REPO, "pr": PR, "merge_commit_sha": "too-short"},
    {"repo": REPO, "pr": PR, "merge_commit_sha": "A" * 40},  # uppercase hex refused
])
def test_validate_report_refuses_a_malformed_body(body):
    report, err = BMR.validate_report(body)
    assert report is None
    assert err == "malformed_body"


# --- process_merge_report: the credential file missing refuses first ---


def test_process_merge_report_refuses_before_any_request_when_the_credential_is_missing(
        tmp_path, monkeypatch):
    missing = tmp_path / "does-not-exist"
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", missing)
    calls = []
    monkeypatch.setattr(GA, "installed_app", lambda: calls.append("github") or (_ for _ in ()).throw(
        AssertionError("GitHub must not be reached when the credential is missing")))
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda *a, **k: calls.append("library"))
    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})
    assert res.ok is False
    assert res.reason == "credential_missing"
    assert res.detail["path"] == str(missing)
    assert calls == []


def test_process_merge_report_refuses_on_an_empty_credential_file(tmp_path, monkeypatch):
    empty = tmp_path / "token"
    empty.write_text("   \n")
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", empty)
    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})
    assert res.ok is False
    assert res.reason == "credential_missing"


def test_process_merge_report_refuses_on_a_non_utf8_credential_file_naming_only_the_path(
        tmp_path, monkeypatch):
    """A credential file that is not valid UTF-8 must be refused the same
    named way a missing one is (credential_missing, naming only the path)
    — read_text()'s UnicodeDecodeError on the bad bytes must not escape to
    the internal_error boundary catch, whose default message would
    otherwise embed the offending byte itself in the response (round 3 of
    #1158, security-reviewer finding)."""
    bad = tmp_path / "token"
    bad.write_bytes(b"\xff\xfe\x00super-secret-token-bytes")
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", bad)

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "credential_missing"
    assert res.detail == {"path": str(bad)}
    assert "super-secret-token-bytes" not in str(res.detail)


def test_process_merge_report_refuses_a_malformed_body_before_reading_the_credential(
        tmp_path, monkeypatch):
    """Shape validation runs first — no credential path even needs to exist
    for a malformed report to be refused."""
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", tmp_path / "unused")
    res = BMR.process_merge_report({"repo": REPO})
    assert res.ok is False
    assert res.reason == "malformed_body"


# --- the merged-at-the-named-commit, item found, lease is its own: reconciles ---


def test_a_merged_pr_with_the_items_own_lease_reconciles(token_file, monkeypatch):
    gh_captured = _stub_github(monkeypatch)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])

    lib_captured = {}

    def fake_merge_reconcile(item_id, *, pr_url, merge_commit_sha, merged_at, merged_by, owner, tok):
        lib_captured.update(item_id=item_id, pr_url=pr_url, merge_commit_sha=merge_commit_sha,
                            merged_at=merged_at, merged_by=merged_by, owner=owner, tok=tok)
        return {"status": "ok", "item": {"id": item_id, "state": "fixed",
                                         "lease_released": {"holder": "co-deck-1"}}}

    monkeypatch.setattr(BMR.IC, "merge_reconcile", fake_merge_reconcile)

    hooks_called = []
    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup",
                        lambda **kw: hooks_called.append(("cleanup", kw)))
    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course",
                        lambda **kw: hooks_called.append(("record", kw)))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is True
    assert res.reason == "reconciled"
    assert res.item_id == "issue_X"
    assert res.detail["item"]["state"] == "fixed"
    assert res.detail["item"]["lease_released"] == {"holder": "co-deck-1"}

    assert lib_captured["item_id"] == "issue_X"
    assert lib_captured["pr_url"] == f"https://github.com/{REPO}/pull/{PR}"
    assert lib_captured["merge_commit_sha"] == COMMIT
    assert lib_captured["merged_by"] == "octocat"
    assert lib_captured["owner"] == BMR.MERGE_RECONCILE_OWNER
    assert lib_captured["tok"] == "tok-123"

    assert gh_captured["method"] == "GET"
    assert gh_captured["url"] == f"{GA.API}/repos/{REPO}/pulls/{PR}"

    assert [name for name, _ in hooks_called] == ["cleanup", "record"]
    assert hooks_called[0][1] == {"item_id": "issue_X"}
    assert hooks_called[1][1] == {"item_id": "issue_X", "merge_commit_sha": COMMIT}


def test_a_merged_pr_confirms_on_github_and_looks_up_the_pr_open_item_exactly_once(
        token_file, monkeypatch):
    """`process_merge_report` itself confirms the merge on GitHub once and
    looks up the `pr-open` item once, for its own reconcile call — and must
    hand both to `enqueue_merge_notice` rather than let that function make
    either read a second time (round 1 of #1186, reviewer finding: before
    this, one merge report minted the App token twice and queried the
    Library's pr-open list twice). `enqueue_merge_notice` runs for real here
    (never stubbed out) so the double read it used to make is the thing
    under test; the registry reads it would otherwise need are stubbed so
    the synthetic repo resolves to a crew and reaches those two calls."""
    import merge_notice as MN
    monkeypatch.setattr(MN.projects, "registered_repo_github_slug", lambda repo: repo)
    monkeypatch.setattr(MN.projects, "crew_for_repo", lambda bare: "fleet-crew")
    monkeypatch.setattr(MN.projects, "load", lambda: {})
    _stub_github(monkeypatch)

    confirm_calls = []
    orig_confirm = BMR.confirm_merge_on_github

    def counting_confirm(repo, pr_number):
        confirm_calls.append((repo, pr_number))
        return orig_confirm(repo, pr_number)

    monkeypatch.setattr(BMR, "confirm_merge_on_github", counting_confirm)

    list_calls = []

    def counting_list(state, tok=None):
        list_calls.append(state)
        return [_pr_open_item()]

    monkeypatch.setattr(BMR.IC, "list_issues_by_state", counting_list)
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "ok", "item": {"id": "issue_X", "state": "fixed"}})
    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup", lambda **kw: None)
    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course", lambda **kw: None)

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is True
    assert res.reason == "reconciled"
    assert confirm_calls == [(REPO, PR)]
    assert list_calls == ["pr-open"]


# --- a post-merge hook raising is logged and swallowed, never surfaced -


def test_a_failing_cleanup_hook_is_logged_and_swallowed_the_write_still_stands(
        token_file, monkeypatch, capsys):
    """The Library write (IC.merge_reconcile) has already succeeded by the
    time the hooks run — trigger_post_merge_cleanup raising must not turn
    a successful reconcile into internal_error; the write stands, and the
    failure is still visible on stderr rather than silently lost (round 3
    of #1158, reviewer and security-reviewer findings: nothing exercised
    this branch before)."""
    _stub_github(monkeypatch)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "ok", "item": {"id": "issue_X", "state": "fixed"}})

    def raising_cleanup(**kw):
        raise RuntimeError("cleanup hook exploded")

    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup", raising_cleanup)
    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course", lambda **kw: None)

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is True
    assert res.reason == "reconciled"
    assert res.item_id == "issue_X"
    err = capsys.readouterr().err
    assert "cleanup hook exploded" in err


def test_a_failing_ledger_hook_is_logged_and_swallowed_the_write_still_stands(
        token_file, monkeypatch, capsys):
    """The same, for record_merge_for_ledger_and_course raising after
    trigger_post_merge_cleanup has already run cleanly: still ok=True,
    reason='reconciled', never internal_error, and the failure still
    reaches stderr (round 3 of #1158, reviewer and security-reviewer
    findings)."""
    _stub_github(monkeypatch)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "ok", "item": {"id": "issue_X", "state": "fixed"}})

    cleanup_calls = []
    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup", lambda **kw: cleanup_calls.append(kw))

    def raising_record(**kw):
        raise RuntimeError("ledger hook exploded")

    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course", raising_record)

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is True
    assert res.reason == "reconciled"
    assert res.item_id == "issue_X"
    assert cleanup_calls == [{"item_id": "issue_X"}]
    err = capsys.readouterr().err
    assert "ledger hook exploded" in err


# --- a blocked item's merged PR is reported, never reconciled (CQ·694) ---


def test_a_blocked_pr_open_item_is_left_pr_open_with_no_merge_reconcile_call(
        token_file, monkeypatch):
    """An item whose post-merge check is an unmet prerequisite reads
    `blocked` (ADR-0074). Its linked PR merging must not reach the
    Library's merge-reconcile route at all — the item stays `pr-open`
    until someone records a met verdict, mirroring the refusal
    `bin/issue-pr-reconcile` already makes for a blocked item with a
    merged PR."""
    _stub_github(monkeypatch)
    item = {**_pr_open_item(), "blocked": True,
           "prerequisites": [{"text": "the post-merge check has not run"}]}
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [item])
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "blocked"
    assert res.item_id == "issue_X"
    assert res.detail["prerequisites"] == [{"text": "the post-merge check has not run"}]
    assert lib_calls == []  # the Library's merge-reconcile route was never called


def test_an_unblocked_item_still_reconciles(token_file, monkeypatch):
    """An item that merely carries `blocked: False` (the ordinary, unblocked
    case) is unaffected by the new check above and still reconciles."""
    _stub_github(monkeypatch)
    item = {**_pr_open_item(), "blocked": False, "prerequisites": []}
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [item])
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "ok", "item": {"id": "issue_X", "state": "fixed"}})
    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup", lambda **kw: None)
    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course", lambda **kw: None)

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is True
    assert res.reason == "reconciled"


def test_a_409_blocked_response_from_the_library_is_reported_not_failed(token_file, monkeypatch):
    """The Library is adding its own refusal on the same condition: a 409
    `reason: "blocked"` from `merge-reconcile` itself (a race where the
    item became blocked between the local check above and this call) comes
    back as the same `blocked` outcome, never `library_error`."""
    _stub_github(monkeypatch)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "blocked",
                         "prerequisites": [{"text": "the post-merge check has not run"}]})

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "blocked"
    assert res.item_id == "issue_X"
    assert res.detail["prerequisites"] == [{"text": "the post-merge check has not run"}]


def test_the_retrys_409_blocked_response_is_reported_not_failed(token_file, monkeypatch):
    """The same 409 `blocked` answer, on `retry_merge_reconcile`'s own call."""
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "blocked",
                         "prerequisites": [{"text": "the post-merge check has not run"}]})

    res = BMR.retry_merge_reconcile(
        "issue_X", pr_url=f"https://github.com/{REPO}/pull/{PR}",
        merge_commit_sha=COMMIT, merged_at="2026-11-08T00:00:00Z", merged_by="octocat")

    assert res.ok is False
    assert res.reason == "blocked"
    assert res.item_id == "issue_X"
    assert res.detail["prerequisites"] == [{"text": "the post-merge check has not run"}]


# --- held by another lease: stays pr-open, names the holder; retry resolves ---


def test_a_lease_held_for_something_else_leaves_the_item_pr_open_and_names_the_holder(
        token_file, monkeypatch):
    _stub_github(monkeypatch)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])
    monkeypatch.setattr(
        BMR.IC, "merge_reconcile",
        lambda *a, **k: {"status": "held", "lease": {"holder": "co-other-1", "crew": "deck"}})

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "held"
    assert res.item_id == "issue_X"
    assert res.detail["lease"] == {"holder": "co-other-1", "crew": "deck"}


def test_once_the_held_lease_is_released_the_retry_resolves_the_item(token_file, monkeypatch):
    calls = []

    def fake_merge_reconcile(item_id, *, pr_url, merge_commit_sha, merged_at, merged_by, owner, tok):
        calls.append((item_id, pr_url, merge_commit_sha, merged_at, merged_by, owner, tok))
        return {"status": "ok", "item": {"id": item_id, "state": "fixed"}}

    monkeypatch.setattr(BMR.IC, "merge_reconcile", fake_merge_reconcile)
    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup", lambda **kw: None)
    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course", lambda **kw: None)

    res = BMR.retry_merge_reconcile(
        "issue_X", pr_url=f"https://github.com/{REPO}/pull/{PR}",
        merge_commit_sha=COMMIT, merged_at="2026-11-08T00:00:00Z", merged_by="octocat")

    assert res.ok is True
    assert res.reason == "reconciled"
    assert calls == [("issue_X", f"https://github.com/{REPO}/pull/{PR}", COMMIT,
                      "2026-11-08T00:00:00Z", "octocat", BMR.MERGE_RECONCILE_OWNER, "tok-123")]


def test_the_retrys_own_already_fixed_answer_is_recorded_as_done(token_file, monkeypatch):
    """The holder resolved the item first — the retry's 409 is read as done,
    not as a failure."""
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: {"status": "already_fixed"})
    res = BMR.retry_merge_reconcile(
        "issue_X", pr_url=f"https://github.com/{REPO}/pull/{PR}",
        merge_commit_sha=COMMIT, merged_at="2026-11-08T00:00:00Z", merged_by="octocat")
    assert res.ok is True
    assert res.reason == "already_fixed"


def test_retry_refuses_before_any_request_when_the_credential_is_missing(tmp_path, monkeypatch):
    missing = tmp_path / "does-not-exist"
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", missing)
    calls = []
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: calls.append(1))
    res = BMR.retry_merge_reconcile(
        "issue_X", pr_url=f"https://github.com/{REPO}/pull/{PR}",
        merge_commit_sha=COMMIT, merged_at="2026-11-08T00:00:00Z", merged_by="octocat")
    assert res.ok is False
    assert res.reason == "credential_missing"
    assert calls == []


# --- not merged: changes nothing, the response says so -----------------


def test_a_pull_request_that_has_not_merged_changes_nothing(token_file, monkeypatch):
    _stub_github(monkeypatch, merged=False)
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "list_issues_by_state",
                        lambda *a, **k: lib_calls.append(1) or [_pr_open_item()])
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "not_merged"
    assert res.detail == {"repo": REPO, "pr": PR}
    assert lib_calls == []  # nothing in the Library was ever touched


# --- a different commit: changes nothing, names both commits -----------


def test_a_report_naming_a_different_commit_than_github_merged_changes_nothing(
        token_file, monkeypatch):
    _stub_github(monkeypatch, merge_commit_sha=OTHER_COMMIT)
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "list_issues_by_state",
                        lambda *a, **k: lib_calls.append(1) or [_pr_open_item()])
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "commit_mismatch"
    assert res.detail == {"reported_merge_commit_sha": COMMIT,
                          "actual_merge_commit_sha": OTHER_COMMIT}
    assert lib_calls == []


# --- a repeated report of the same merge changes nothing further -------


def test_a_repeated_report_of_an_already_reconciled_merge_changes_nothing_further(
        token_file, monkeypatch):
    """Once the item has left pr-open, find_pr_open_item finds no match —
    the second report is a no-op, the same "changes nothing" outcome as the
    first report would get if nothing had ever linked this PR."""
    _stub_github(monkeypatch)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [])
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "no_matching_item"
    assert lib_calls == []


# --- the report's own claims disagree with GitHub: GitHub's answer wins ---


def test_a_report_that_disagrees_with_github_acts_only_on_githubs_answer(token_file, monkeypatch):
    """Deck's report claims a merge at COMMIT; GitHub's own record (merged
    at OTHER_COMMIT) is what this route acts on — the mismatch refusal
    names GitHub's commit, never substitutes the report's claim for it."""
    _stub_github(monkeypatch, merge_commit_sha=OTHER_COMMIT)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.reason == "commit_mismatch"
    assert res.detail["actual_merge_commit_sha"] == OTHER_COMMIT
    assert lib_calls == []


def test_a_report_naming_a_pr_github_says_is_not_merged_is_not_trusted_either(
        token_file, monkeypatch):
    """Even a report whose shape looks fine is refused on GitHub's own
    'not merged' answer, never on the report's own unstated assumption that
    it had merged."""
    _stub_github(monkeypatch, merged=False)
    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})
    assert res.reason == "not_merged"


# --- GitHub cannot be asked at all --------------------------------------


def test_github_unreachable_is_reported_and_changes_nothing(token_file, monkeypatch):
    monkeypatch.setattr(GA, "installed_app",
                        lambda: (_ for _ in ()).throw(GA.Unreadable("no App key")))
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda *a, **k: lib_calls.append(1))
    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})
    assert res.ok is False
    assert res.reason == "github_unreachable"
    assert lib_calls == []


def test_a_non_200_pull_request_read_is_github_unreachable(token_file, monkeypatch):
    _stub_github(monkeypatch, pr_code=404)
    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})
    assert res.ok is False
    assert res.reason == "github_unreachable"


def test_a_pull_request_read_with_a_non_json_body_is_github_unreachable(token_file, monkeypatch):
    """GA.request's own success path does not guard json.loads (unlike its
    HTTPError path): a 200 whose body is not valid JSON raises
    json.JSONDecodeError straight out of the call. That must come back as
    the same clean refusal an unreachable GitHub gets, never escape
    process_merge_report, and leave the Library untouched."""
    import json as json_mod

    _stub_github(monkeypatch)
    monkeypatch.setattr(
        GA, "request",
        lambda *a, **k: (_ for _ in ()).throw(
            json_mod.JSONDecodeError("Expecting value", "not json", 0)))
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "github_unreachable"
    assert lib_calls == []


def test_a_merged_by_field_of_the_wrong_type_does_not_raise(token_file, monkeypatch):
    """GitHub's own `merged_by` is ordinarily an object or null; a value of
    the wrong type must not raise AttributeError out of
    confirm_merge_on_github — it is read as unknown (None) and the route
    proceeds as normal."""
    _stub_github(monkeypatch)
    monkeypatch.setattr(
        GA, "request",
        lambda *a, **k: (200, {"merged": True, "merge_commit_sha": COMMIT,
                               "merged_at": "2026-11-08T00:00:00Z", "merged_by": "octocat"}))
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])

    lib_captured = {}

    def fake_merge_reconcile(item_id, *, pr_url, merge_commit_sha, merged_at, merged_by, owner, tok):
        lib_captured.update(merged_by=merged_by)
        return {"status": "ok", "item": {"id": item_id, "state": "fixed"}}

    monkeypatch.setattr(BMR.IC, "merge_reconcile", fake_merge_reconcile)
    monkeypatch.setattr(BMR, "trigger_post_merge_cleanup", lambda **kw: None)
    monkeypatch.setattr(BMR, "record_merge_for_ledger_and_course", lambda **kw: None)

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is True
    assert res.reason == "reconciled"
    assert lib_captured["merged_by"] == ""


def test_a_non_object_library_body_during_the_item_lookup_is_reported_and_changes_nothing(
        token_file, monkeypatch):
    """A Library response that is valid JSON but not an object (a bare list,
    say) must not raise AttributeError out of list_issues_by_state and
    escape process_merge_report — it comes back as the same clean refusal
    an unreachable Library gets, and the Library write is never reached."""
    import issue_client as IC

    _stub_github(monkeypatch)

    def fake_urlopen(req, timeout=None):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"[1, 2, 3]"

        return _Resp()

    monkeypatch.setattr(IC.urllib.request, "urlopen", fake_urlopen)
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "library_unreachable"
    assert lib_calls == []  # nothing in the Library was ever touched


# --- the Library cannot be read for the item lookup ---------------------


def test_a_library_failure_during_the_item_lookup_is_reported_and_changes_nothing(
        token_file, monkeypatch):
    """The item lookup runs after GitHub has already confirmed the merge —
    a Library hiccup here must still come back as a clean refusal, the
    same as a GitHub or credential failure earlier in the route, rather
    than an uncaught IssueQueueUnavailable escaping process_merge_report."""
    import issue_client as IC

    _stub_github(monkeypatch)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state",
                        lambda *a, **k: (_ for _ in ()).throw(
                            IC.IssueQueueUnavailable("could not read the issue queue: timed out")))
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "library_unreachable"
    assert "timed out" in res.detail["error"]
    assert lib_calls == []  # nothing in the Library was ever touched


# --- confirm_merge_on_github's own unit coverage ------------------------


def test_confirm_merge_on_github_returns_not_merged_without_reading_commit_fields(monkeypatch):
    _stub_github(monkeypatch, merged=False)
    state = BMR.confirm_merge_on_github(REPO, PR)
    assert state.merged is False
    assert state.merge_commit_sha is None


def test_confirm_merge_on_github_reads_the_merge_fields(monkeypatch):
    _stub_github(monkeypatch, merge_commit_sha=COMMIT, merged_at="2026-11-08T01:02:03Z",
                merged_by="example-merger")
    state = BMR.confirm_merge_on_github(REPO, PR)
    assert state.merged is True
    assert state.merge_commit_sha == COMMIT
    assert state.merged_at == "2026-11-08T01:02:03Z"
    assert state.merged_by == "example-merger"


def test_confirm_merge_on_github_reads_head_sha_on_a_merged_pr(monkeypatch):
    _stub_github(monkeypatch, merged=True, head_sha=OTHER_COMMIT)
    state = BMR.confirm_merge_on_github(REPO, PR)
    assert state.head_sha == OTHER_COMMIT


def test_confirm_merge_on_github_reads_head_sha_on_an_unmerged_pr(monkeypatch):
    _stub_github(monkeypatch, merged=False, head_sha=OTHER_COMMIT)
    state = BMR.confirm_merge_on_github(REPO, PR)
    assert state.head_sha == OTHER_COMMIT


def test_confirm_merge_on_github_head_sha_is_none_without_a_head_key(monkeypatch):
    _stub_github(monkeypatch, merged=False)
    state = BMR.confirm_merge_on_github(REPO, PR)
    assert state.head_sha is None


def test_confirm_merge_on_github_raises_on_a_bad_key(monkeypatch):
    monkeypatch.setattr(GA, "installed_app",
                        lambda: GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))
    monkeypatch.setattr(GA, "key_problem", lambda *a, **k: "bad mode")
    with pytest.raises(BMR.GitHubConfirmationError):
        BMR.confirm_merge_on_github(REPO, PR)


@pytest.mark.parametrize("broken_call,exc", [
    ("app_jwt", OSError("openssl: permission denied")),
    ("installation_for_owner", OSError("transport failure")),
    ("installation_for_owner", ValueError("Expecting value: line 1 column 1 (char 0)")),
    ("installation_token", OSError("transport failure")),
    ("installation_token", ValueError("Expecting value: line 1 column 1 (char 0)")),
])
def test_an_app_token_call_that_raises_oserror_or_valueerror_is_a_clean_refusal(
        monkeypatch, broken_call, exc):
    """Every call in the app_jwt/installation_for_owner/installation_token
    block can raise OSError (a GA.request transport failure) or ValueError
    (GA.request's success path does not guard json.loads) uncaught — each
    must come back as GitHubConfirmationError, never escape
    confirm_merge_on_github itself (round 2 of #1158, security-reviewer
    finding)."""
    monkeypatch.setattr(GA, "installed_app",
                        lambda: GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))
    monkeypatch.setattr(GA, "key_problem", lambda *a, **k: None)
    monkeypatch.setattr(GA, "app_jwt", lambda *a, **k: "jwt.x.y")
    monkeypatch.setattr(GA, "installation_for_owner", lambda *a, **k: {"id": 999})
    monkeypatch.setattr(GA, "installation_token", lambda *a, **k: "ghs_x")

    def raiser(*a, **k):
        raise exc

    monkeypatch.setattr(GA, broken_call, raiser)
    with pytest.raises(BMR.GitHubConfirmationError):
        BMR.confirm_merge_on_github(REPO, PR)


@pytest.mark.parametrize("broken_call,exc", [
    ("app_jwt", OSError("openssl: permission denied")),
    ("installation_for_owner", OSError("transport failure")),
    ("installation_token", ValueError("Expecting value: line 1 column 1 (char 0)")),
])
def test_an_app_token_call_failure_is_reported_and_changes_nothing(
        token_file, monkeypatch, broken_call, exc):
    """The same failures, exercised through the whole route: a clean
    refusal, and the Library is never touched."""
    monkeypatch.setattr(GA, "installed_app",
                        lambda: GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))
    monkeypatch.setattr(GA, "key_problem", lambda *a, **k: None)
    monkeypatch.setattr(GA, "app_jwt", lambda *a, **k: "jwt.x.y")
    monkeypatch.setattr(GA, "installation_for_owner", lambda *a, **k: {"id": 999})
    monkeypatch.setattr(GA, "installation_token", lambda *a, **k: "ghs_x")

    def raiser(*a, **k):
        raise exc

    monkeypatch.setattr(GA, broken_call, raiser)
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda *a, **k: lib_calls.append(1))
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "github_unreachable"
    assert lib_calls == []


# --- the last-resort boundary catch at process_merge_report -------------


def test_an_unexpected_exception_from_a_dependency_is_a_clean_internal_refusal(
        token_file, monkeypatch):
    """Nothing in validate_report, confirm_merge_on_github or
    find_pr_open_item names TypeError as a possible failure — an unexpected
    one from a dependency still must not escape process_merge_report. This
    is the backstop for a failure mode the specific catches elsewhere in
    this module do not (yet) name, never a substitute for naming one once
    it is found."""
    def boom(*a, **k):
        raise TypeError("an unexpected failure no specific catch names")

    monkeypatch.setattr(GA, "installed_app", boom)
    lib_calls = []
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda *a, **k: lib_calls.append(1))
    monkeypatch.setattr(BMR.IC, "merge_reconcile", lambda *a, **k: lib_calls.append(1))

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "internal_error"
    assert "TypeError" in res.detail["error"]
    assert lib_calls == []


def test_the_boundary_catch_keeps_the_exceptions_message_out_of_the_response(
        token_file, monkeypatch, capsys):
    """The response detail carries only the exception's class name — its
    message, which might carry anything nobody has checked (a non-UTF-8
    credential file's UnicodeDecodeError embeds a byte of that file, for
    instance), goes to stderr instead, never to the caller across the mTLS
    boundary (round 3 of #1158, security-reviewer finding)."""
    marker = "super-secret-marker-xyz"

    def boom(*a, **k):
        raise TypeError(marker)

    monkeypatch.setattr(GA, "installed_app", boom)

    res = BMR.process_merge_report({"repo": REPO, "pr": PR, "merge_commit_sha": COMMIT})

    assert res.ok is False
    assert res.reason == "internal_error"
    assert res.detail == {"error": "TypeError"}
    assert marker not in str(res.detail)
    err = capsys.readouterr().err
    assert marker in err


# --- find_pr_open_item: both wire shapes, no org pin --------------------


def test_find_pr_open_item_matches_the_loopback_refs_shape():
    issue = {"id": "issue_Y", "refs": {"repo": REPO, "pr": PR, "url": f"https://github.com/{REPO}/pull/{PR}"}}
    import issue_client as IC

    def fake_list(state, tok=None):
        assert state == "pr-open"
        return [issue]

    import bosun_merge_reconcile as bmr_mod
    orig = IC.list_issues_by_state
    IC.list_issues_by_state = fake_list
    try:
        assert bmr_mod.find_pr_open_item(REPO, PR, tok="t") == "issue_Y"
    finally:
        IC.list_issues_by_state = orig


def test_find_pr_open_item_matches_the_flattened_mcp_shape(monkeypatch):
    issue = {"id": "issue_Z", "pr_repo": REPO, "pr": PR}
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [issue])
    assert BMR.find_pr_open_item(REPO, PR, tok="t") == "issue_Z"


def test_find_pr_open_item_falls_back_to_pr_url_when_no_repo_number_pair(monkeypatch):
    issue = {"id": "issue_W", "pr_url": f"https://github.com/{REPO}/pull/{PR}"}
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [issue])
    assert BMR.find_pr_open_item(REPO, PR, tok="t") == "issue_W"


def test_find_pr_open_item_accepts_a_non_convivy_synthetic_repo(monkeypatch):
    """No org pin: a synthetic owner/repo (never real convivy) still
    resolves, unlike bin/issue-pr-reconcile's own convivy-only matcher."""
    issue = {"id": "issue_V", "pr_repo": "some-other-org/some-other-repo", "pr": "3"}
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [issue])
    assert BMR.find_pr_open_item("some-other-org/some-other-repo", "3", tok="t") == "issue_V"


def test_find_pr_open_item_returns_none_when_nothing_matches(monkeypatch):
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])
    assert BMR.find_pr_open_item("someone-else/other-repo", "99", tok="t") is None


def test_find_pr_open_item_refuses_a_different_repos_same_numbered_pr(monkeypatch):
    """A report naming a different repository than the item's own linked
    pull request must not match it merely because the PR number agrees —
    _item_pr_ref's comparison is on the full (repo, number) pair, with no
    org pin to otherwise catch a cross-repo collision."""
    item = _pr_open_item(repo=REPO, pr=PR)
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [item])
    assert BMR.find_pr_open_item("some-other-org/some-other-repo", PR, tok="t") is None


def test_find_pr_open_issue_passes_a_given_deadline_through(monkeypatch):
    captured = {}

    def fake_list(state, tok=None, deadline=None):
        captured["deadline"] = deadline
        return [_pr_open_item()]

    monkeypatch.setattr(BMR.IC, "list_issues_by_state", fake_list)
    deadline = BMR.IC.deadline_in(5.0)
    assert BMR._find_pr_open_issue(REPO, PR, tok="t", deadline=deadline) is not None
    assert captured["deadline"] == deadline


def test_find_pr_open_issue_without_a_deadline_calls_list_issues_by_state_unchanged(monkeypatch):
    """No `deadline` keyword at all reaches `list_issues_by_state` when this
    function's own caller gives none — the exact call every caller before
    this parameter existed already made, so a stub with that strict
    signature (as the other test_find_pr_open_item_* tests above use) still
    works unmodified."""
    monkeypatch.setattr(BMR.IC, "list_issues_by_state", lambda state, tok=None: [_pr_open_item()])
    assert BMR._find_pr_open_issue(REPO, PR, tok="t") is not None
