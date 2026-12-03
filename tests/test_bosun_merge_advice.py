"""bosun_merge_advice — the Keel's pre-merge advice route (E5·1,
issue_01M174ASV34JDW20XB01QN2CAG; deck/decisions/0003).

Every test here stubs GitHub (`bosun_merge_reconcile.confirm_merge_on_
github`, as a whole function — its own internals are covered by
tests/test_bosun_merge_reconcile.py) and the Library
(`bosun_merge_reconcile._find_pr_open_issue`/`issue_client.list_leases`)
directly — never a real network call, and never the real credential file
this module reads through `bosun_merge_reconcile._merge_reconcile_token`
(`MERGE_RECONCILE_TOKEN_PATH` is monkeypatched to a `tmp_path` file in every
test that needs one present, the same `token_file` fixture
tests/test_bosun_merge_reconcile.py already uses). Repository names are
synthetic (`example-org/example-repo`), never a real convivy repository.
"""
from __future__ import annotations

import threading

import pytest

import bosun_merge_advice as BMA
import bosun_merge_reconcile as BMR
import issue_client as IC

REPO = "example-org/example-repo"
PR = "7"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def _pr_open_item(item_id="issue_X", repo=REPO, pr=PR, *, parent_id=None,
                  item_type=None, blocked=False, prerequisites=None):
    item = {"id": item_id, "state": "pr-open", "pr_repo": repo, "pr": pr,
           "pr_url": f"https://github.com/{repo}/pull/{pr}", "blocked": blocked}
    if parent_id is not None:
        item["parent_id"] = parent_id
    if item_type is not None:
        item["type"] = item_type
    if prerequisites is not None:
        item["prerequisites"] = prerequisites
    return item


def _lease(root_id, taken_for, *, holder="co-other-1"):
    return {"root_id": root_id, "taken_for": taken_for, "holder": holder}


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    path = tmp_path / "bosun-merge-reconcile-token"
    path.write_text("tok-123\n")
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", path)
    return path


@pytest.fixture
def tight_deadlines(monkeypatch):
    """A tiny deadline for both reads, so a stub that sleeps past it proves
    the timeout path without a real multi-second test."""
    monkeypatch.setattr(BMA, "GITHUB_READ_DEADLINE_S", 0.05)
    monkeypatch.setattr(BMA, "LIBRARY_READ_DEADLINE_S", 0.05)


@pytest.fixture
def deadline_block():
    """A stub-maker for a timeout test: the stub it returns blocks on an
    Event rather than `time.sleep`ing a fixed duration past the test's own
    deadline. `_call_with_deadline` leaves its worker thread running after
    this fixture's test returns (there is no way to cancel a blocking call
    from outside it, the same reason the production code never joins that
    thread either) — so this fixture's own teardown sets the event and
    joins every thread that appeared during the test, finishing that
    worker before the next fixture torn down (`monkeypatch`, by fixture
    order) undoes the very stubs the worker is about to make its last
    calls through."""
    released = threading.Event()
    before = {t.ident for t in threading.enumerate()}

    def make_stub(return_value):
        def stub(*args, **kwargs):
            released.wait(timeout=5)
            return return_value
        return stub

    yield make_stub
    released.set()
    for t in threading.enumerate():
        if t.ident not in before:
            t.join(timeout=5)


def _stub_github_head(monkeypatch, *, head_sha=HEAD, merged=False):
    monkeypatch.setattr(BMR, "confirm_merge_on_github",
                        lambda repo, pr_number: BMR.GitHubMergeState(merged=merged, head_sha=head_sha))


def _stub_library(monkeypatch, *, item=None, leases=None):
    monkeypatch.setattr(BMR, "_find_pr_open_issue",
                        lambda repo, pr_number, tok=None, deadline=None: item)
    monkeypatch.setattr(IC, "list_leases", lambda state="all", tok=None: leases or [])


# --- _read_library_for_advice bounds the item read's own deadline ---------


def test_read_library_for_advice_passes_its_own_deadline_to_the_item_read(monkeypatch):
    captured = {}

    def fake_find(repo, pr_number, tok=None, deadline=None):
        captured["deadline"] = deadline
        return _pr_open_item(repo=repo, pr=pr_number)

    monkeypatch.setattr(BMR, "_find_pr_open_issue", fake_find)
    monkeypatch.setattr(IC, "list_leases", lambda state="all", tok=None: [])

    before = IC.deadline_in(0.0)
    BMA._read_library_for_advice(REPO, PR, "tok-123")
    after = IC.deadline_in(BMA.LIBRARY_READ_DEADLINE_S)

    assert captured["deadline"] is not None
    assert before <= captured["deadline"] <= after


# --- validate_merge_advice_request -----------------------------------------


def test_validate_merge_advice_request_accepts_the_documented_shape():
    req, err = BMA.validate_merge_advice_request({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert err is None
    assert req == {"repo": REPO, "pr": PR, "head_sha": HEAD}


def test_validate_merge_advice_request_accepts_an_integer_pr():
    req, err = BMA.validate_merge_advice_request({"repo": REPO, "pr": 7, "head_sha": HEAD})
    assert err is None
    assert req["pr"] == "7"


@pytest.mark.parametrize("body", [
    {}, None, "not a dict", 7,
    {"repo": REPO, "pr": PR},  # missing head_sha
    {"repo": "not-a-repo", "pr": PR, "head_sha": HEAD},
    {"repo": REPO, "pr": "not-a-number", "head_sha": HEAD},
    {"repo": REPO, "pr": True, "head_sha": HEAD},  # bool is not a pr number
    {"repo": REPO, "pr": PR, "head_sha": "too-short"},
    {"repo": REPO, "pr": PR, "head_sha": "A" * 40},  # uppercase hex refused
    {"repo": REPO, "pr": PR, "head_sha": "a" * 40 + "\n"},  # trailing newline refused
])
def test_validate_merge_advice_request_refuses_a_malformed_body(body):
    req, err = BMA.validate_merge_advice_request(body)
    assert req is None
    assert err == "bad_request"


# --- credential_missing ------------------------------------------------


def test_process_merge_advice_refuses_before_any_request_when_the_credential_is_missing(
        tmp_path, monkeypatch):
    missing = tmp_path / "does-not-exist"
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", missing)
    calls = []
    monkeypatch.setattr(BMR, "confirm_merge_on_github",
                        lambda *a, **k: calls.append("github") or (_ for _ in ()).throw(
                            AssertionError("GitHub must not be reached when the credential is missing")))
    monkeypatch.setattr(BMR, "_find_pr_open_issue",
                        lambda *a, **k: calls.append("library"))
    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert res.ok is False
    assert res.reason == "credential_missing"
    assert calls == []


def test_process_merge_advice_refuses_a_bad_request_before_reading_the_credential(tmp_path, monkeypatch):
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", tmp_path / "unused")
    res = BMA.process_merge_advice({"repo": REPO})
    assert res.ok is False
    assert res.reason == "bad_request"


# --- github_unreachable -------------------------------------------------


def test_process_merge_advice_reports_github_unreachable_on_a_confirmation_error(token_file, monkeypatch):
    def raise_confirmation_error(repo, pr_number):
        raise BMR.GitHubConfirmationError("the install's GitHub App could not be read")

    monkeypatch.setattr(BMR, "confirm_merge_on_github", raise_confirmation_error)
    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert res.ok is False
    assert res.reason == "github_unreachable"
    assert res.clear is None


def test_process_merge_advice_reports_github_unreachable_on_a_timeout(
        token_file, tight_deadlines, monkeypatch, deadline_block):
    monkeypatch.setattr(
        BMR, "confirm_merge_on_github",
        deadline_block(BMR.GitHubMergeState(merged=False, head_sha=HEAD)))
    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert res.ok is False
    assert res.reason == "github_unreachable"


# --- head_moved -----------------------------------------------------------


def test_process_merge_advice_reports_head_moved_when_github_reads_a_different_head(
        token_file, monkeypatch):
    _stub_github_head(monkeypatch, head_sha=OTHER_HEAD)
    calls = []
    monkeypatch.setattr(BMR, "_find_pr_open_issue",
                        lambda *a, **k: calls.append("library"))

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is False
    assert res.reason == "head_moved"
    assert res.detail == {"read": HEAD, "current": OTHER_HEAD}
    # The Library is never consulted once the head has already moved.
    assert calls == []


# --- library_unreachable -------------------------------------------------


def test_process_merge_advice_reports_library_unreachable_when_the_item_lookup_fails(
        token_file, monkeypatch):
    _stub_github_head(monkeypatch)

    def raise_unavailable(repo, pr_number, tok=None, deadline=None):
        raise IC.IssueQueueUnavailable("could not read the issue queue")

    monkeypatch.setattr(BMR, "_find_pr_open_issue", raise_unavailable)
    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert res.ok is False
    assert res.reason == "library_unreachable"


def test_process_merge_advice_reports_library_unreachable_on_a_timeout(
        token_file, tight_deadlines, monkeypatch, deadline_block):
    _stub_github_head(monkeypatch)
    monkeypatch.setattr(BMR, "_find_pr_open_issue", deadline_block(_pr_open_item()))
    # The worker thread released after this test's own teardown still runs
    # `_read_library_for_advice` to the end, including this second Library
    # read — stubbed so that run never reaches the real client.
    monkeypatch.setattr(IC, "list_leases", lambda state="all", tok=None: [])
    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert res.ok is False
    assert res.reason == "library_unreachable"


# --- no_work_item ----------------------------------------------------------


def test_process_merge_advice_reports_no_work_item_when_nothing_links_the_pr(
        token_file, monkeypatch):
    _stub_github_head(monkeypatch)
    _stub_library(monkeypatch, item=None)

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is False
    assert res.reason == "no_work_item"


# --- lease_mismatch ----------------------------------------------------


def test_process_merge_advice_reports_lease_mismatch_when_the_epics_lease_is_someone_elses(
        token_file, monkeypatch):
    _stub_github_head(monkeypatch)
    item = _pr_open_item(parent_id="issue_epic")
    _stub_library(monkeypatch, item=item, leases=[_lease("issue_epic", "issue_other", holder="co-other-1")])

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is False
    assert res.reason == "lease_mismatch"
    assert res.detail == {
        "held": {"holder": "co-other-1", "item_id": "issue_other", "root_id": "issue_epic"},
        "attempted": {"item_id": "issue_X"},
    }


def test_process_merge_advice_is_clear_when_the_lease_is_the_items_own(token_file, monkeypatch):
    _stub_github_head(monkeypatch)
    item = _pr_open_item(parent_id="issue_epic")
    _stub_library(monkeypatch, item=item, leases=[_lease("issue_epic", "issue_X", holder="co-deck-1")])

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is True
    assert res.reason == "clear"


def test_process_merge_advice_is_clear_when_no_lease_covers_the_epic_at_all(token_file, monkeypatch):
    _stub_github_head(monkeypatch)
    item = _pr_open_item(parent_id="issue_epic")
    _stub_library(monkeypatch, item=item, leases=[])

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is True
    assert res.reason == "clear"


def test_process_merge_advice_is_clear_when_an_epic_item_itself_holds_its_own_lease(
        token_file, monkeypatch):
    """An epic checked out directly has no `parent_id` of its own — its root
    is its own id (`cost_join._epic_for_item`'s own rule, reused by
    `_epic_root_for_item`), so its own lease at that root must still read
    as a match, never a mismatch."""
    _stub_github_head(monkeypatch)
    item = _pr_open_item(item_id="issue_epic", item_type="epic")
    _stub_library(monkeypatch, item=item, leases=[_lease("issue_epic", "issue_epic", holder="co-deck-1")])

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is True
    assert res.reason == "clear"


# --- blocked -----------------------------------------------------------


def test_process_merge_advice_reports_blocked_when_the_item_has_unmet_prerequisites(
        token_file, monkeypatch):
    _stub_github_head(monkeypatch)
    item = _pr_open_item(blocked=True, prerequisites=["issue_dep"])
    _stub_library(monkeypatch, item=item, leases=[])

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is False
    assert res.reason == "blocked"
    assert res.detail == {"prerequisites": ["issue_dep"]}


def test_process_merge_advice_reports_lease_mismatch_before_blocked_when_both_apply(
        token_file, monkeypatch):
    _stub_github_head(monkeypatch)
    item = _pr_open_item(parent_id="issue_epic", blocked=True, prerequisites=["issue_dep"])
    _stub_library(monkeypatch, item=item, leases=[_lease("issue_epic", "issue_other")])

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.reason == "lease_mismatch"


# --- clear ----------------------------------------------------------------


def test_process_merge_advice_is_clear_when_every_check_passes(token_file, monkeypatch):
    _stub_github_head(monkeypatch)
    item = _pr_open_item()
    _stub_library(monkeypatch, item=item, leases=[])

    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})

    assert res.ok is True
    assert res.clear is True
    assert res.reason == "clear"
    assert res.detail == {}


# --- internal_error --------------------------------------------------------


def test_process_merge_advice_reports_internal_error_on_an_unexpected_exception(
        token_file, monkeypatch):
    def raise_unexpected(repo, pr_number):
        raise ValueError("something this module does not name")

    monkeypatch.setattr(BMR, "confirm_merge_on_github", raise_unexpected)
    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert res.ok is False
    assert res.reason == "internal_error"
    assert res.clear is None


# --- message is always capped at 200 characters ---------------------------


@pytest.mark.parametrize("make_outcome", [
    lambda: BMA.MergeAdviceOutcome(ok=False, reason="credential_missing",
                                   message=BMA._cap_message("x" * 500)),
    lambda: BMA.MergeAdviceOutcome(ok=True, clear=False, reason="head_moved",
                                   message=BMA._cap_message("y" * 500)),
])
def test_message_is_capped_at_200_characters(make_outcome):
    outcome = make_outcome()
    assert len(outcome.message) <= 200


def test_process_merge_advice_caps_a_long_credential_path_message(tmp_path, monkeypatch):
    missing = tmp_path / ("x" * 400)
    monkeypatch.setattr(BMR, "MERGE_RECONCILE_TOKEN_PATH", missing)
    res = BMA.process_merge_advice({"repo": REPO, "pr": PR, "head_sha": HEAD})
    assert res.reason == "credential_missing"
    assert len(res.message) <= 200
