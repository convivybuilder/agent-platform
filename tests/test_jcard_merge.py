"""`agentctl jcard-merge <N> -R <owner>/<repo>` (platform/decisions/0111 item 2,
the jcard auto-merge experiment): the one command through which an agent
merges a pull request on the jcard repository.

NO TEST HERE MAKES A REAL NETWORK CALL OR READS A REAL CREDENTIAL FILE. Every
GitHub read/write is a fake (`_fake_pr_view`, `_stamp_comment`, imported from
`test_agentctl.py`, plus a local fake for `GA.request`'s own PUT); every App
key path and App id is configured through a throwaway operator config file,
`CONVIVY_OPERATOR_CONFIG` repointed at it, never this machine's real
`~/.config/convivy/operator.json`. Every owner and repository name below is
synthetic (`example-org`), never the real GitHub organisation this install
runs under.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import operator_config

from test_agentctl import _fake_pr_view, _ns, _stamp_comment, _trust_all_stamps

REPO = "example-org/jcard"


def _jcard_operator_config(tmp_path: Path, *, owners=("example-org",),
                           app_id="123456") -> Path:
    path = tmp_path / "operator.json"
    data = {}
    if owners is not None:
        data["jcard_repository_owners"] = list(owners)
    if app_id is not None:
        data["jcard_merge_app_id"] = app_id
    path.write_text(json.dumps(data))
    return path


def _allow_jcard_repo(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv(operator_config.ENV_VAR, str(_jcard_operator_config(tmp_path, **kw)))


def _no_mint(agentctl, monkeypatch):
    """Fails the test the instant `cmd_jcard_merge` mints the jcard merge App's
    own token — the refusal under test must happen strictly before this."""
    def _boom(*a, **k):
        raise AssertionError("jcard-merge must not mint the jcard merge App's "
                             "token after this refusal")
    monkeypatch.setattr(agentctl.GA, "mint_token", _boom)


def _stub_jcard_merge_mint(agentctl, monkeypatch, tmp_path, *, owner="example-org",
                           token="ghs_jcard_merge_token", inst_id=918273645):
    """Every primitive `GA.mint`/`GA.mint_token` calls for the `jcard-merge`
    verb, stubbed the same way `test_agentctl.py`'s own mint tests stub
    `GA.installed_app`'s primitives (`test_mint_run_github_token_scopes_...`)
    — no real key, no real JWT, no real network. Returns a dict a test reads
    `["revoked"]` off, set True once `GA.mint_token`'s own revoke runs."""
    monkeypatch.setattr(agentctl.GA, "mint_log_path", lambda: tmp_path / "mint-log.jsonl")
    monkeypatch.setattr(agentctl.GA, "jcard_merge_key_path",
                        lambda: tmp_path / "agent-merge-app.pem")
    monkeypatch.setattr(agentctl.GA, "key_problem", lambda path, label=None: None)
    monkeypatch.setattr(agentctl.GA, "app_jwt", lambda path, app_id: "jwt.x.y")
    monkeypatch.setattr(
        agentctl.GA, "installation_for_owner",
        lambda jwt, o, *, label=None, opener=None: {"id": inst_id, "account": {"login": o}})
    monkeypatch.setattr(
        agentctl.GA, "installation_token_payload",
        lambda jwt, iid, *, repositories=None, permissions=None, opener=None: {
            "token": token, "permissions": permissions,
            "repository_selection": "selected", "expires_at": "2026-12-01T00:00:00Z"})
    state = {"revoked": False}

    def _revoke(tok, opener=None):
        state["revoked"] = True
        return True
    monkeypatch.setattr(agentctl.GA, "revoke_installation_token", _revoke)
    return state


def _stub_admission(agentctl, monkeypatch, answer=None):
    """`issue_client.check_merge_admission` — the Library's own gate `cmd_jcard_merge`
    asks once its own conditions hold (CQ·534, E39). Approves by default;
    `answer` replaces it with a refusal body, or an exception to raise. Records
    each ask's arguments, so a test can assert the head sent is the head the
    PUT is pinned to."""
    import issue_client as IC
    calls = []

    def fake(repo_, pr_, head_sha_, requester_, **kw):
        calls.append({"repo": repo_, "pr": pr_, "head_sha": head_sha_,
                      "requester": requester_})
        if isinstance(answer, BaseException):
            raise answer
        if answer is not None:
            return answer
        return {"approved": True, "reason": "", "head_sha": head_sha_,
                "enforced": True, "missing": []}
    monkeypatch.setattr(IC, "check_merge_admission", fake)
    return calls


def _stub_merge_put(agentctl, monkeypatch, response):
    """`GA.request`'s own PUT .../pulls/{n}/merge, the one direct call
    `cmd_jcard_merge` makes once minted — never through `GA.mint`'s own
    `installation_token_payload`. Records every call made."""
    calls = []

    def _request(method, url, bearer, body, opener=None):
        calls.append({"method": method, "url": url, "bearer": bearer, "body": body})
        return response
    monkeypatch.setattr(agentctl.GA, "request", _request)
    return calls


def _approved_pr(agentctl, monkeypatch, *, head, rounds_by_role=None):
    """A PR view both required roles APPROVE at `head`, green CI, no hold —
    `_review_status_decision` reads PASS off it. `rounds_by_role` maps a role
    to a count of distinct rounds (run-ids) to post for it; a role absent
    from the mapping gets exactly one (`"r-<role>"`)."""
    _trust_all_stamps(agentctl, monkeypatch)
    rounds_by_role = dict(rounds_by_role or {})
    comments = []
    for role in ("reviewer", "security-reviewer"):
        n = rounds_by_role.get(role, 1)
        for i in range(n):
            comments.append(_stamp_comment(agentctl, role, head, run_id=f"r-{role}-{i}"))
    _fake_pr_view(agentctl, monkeypatch, head=head, rollup=[{"conclusion": "SUCCESS"}],
                 comments=comments)


# --- refusal 1: any repository but <owner>/jcard, before any key read or ----
# network call --------------------------------------------------------------

def test_jcard_merge_refuses_a_non_jcard_repository_before_any_key_read_or_request(
        agentctl, monkeypatch, tmp_path):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])

    def _boom(*a, **k):
        raise AssertionError("jcard-merge must refuse before reading a key or "
                             "making a network call")
    monkeypatch.setattr(agentctl, "_gh_run_env", _boom)
    monkeypatch.setattr(agentctl, "_review_status_decision", _boom)
    monkeypatch.setattr(agentctl.GA, "mint_token", _boom)
    monkeypatch.setattr(agentctl.GA, "request", _boom)

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo="example-org/agent-platform"))
    assert rc != 0


# --- refusal 2: a FAIL verdict ----------------------------------------------

def test_jcard_merge_refuses_on_a_fail_verdict_and_mints_nothing(
        agentctl, monkeypatch, tmp_path, capsys):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    _no_mint(agentctl, monkeypatch)
    head = "f" * 40
    _trust_all_stamps(agentctl, monkeypatch)
    _fake_pr_view(agentctl, monkeypatch, head=head, rollup=[{"conclusion": "SUCCESS"}],
                 comments=[_stamp_comment(agentctl, "reviewer", head,
                                          verdict="REQUEST_CHANGES"),
                           _stamp_comment(agentctl, "security-reviewer", head)])

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    assert rc != 0
    assert "not PASS" in capsys.readouterr().err


# --- refusal 2b: a terminal PR (already merged or closed) ------------------

@pytest.mark.parametrize("state,merged_at", [
    ("MERGED", "2026-11-01T00:00:00Z"),
    ("CLOSED", None),
])
def test_jcard_merge_refuses_a_terminal_pr_and_mints_nothing(
        agentctl, monkeypatch, tmp_path, capsys, state, merged_at):
    """`_review_status_decision` reports a MERGED PR as `ok=True` (`terminal=
    "merged"`, its own "nothing to gate"); `cmd_jcard_merge` must refuse on
    `decision.terminal`, never on `decision.ok` alone, or it would try to
    merge an already-merged PR a second time."""
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    _no_mint(agentctl, monkeypatch)
    head = "f" * 40

    def fake(pr, fields, repo=None, env=None):
        return {"headRefOid": head, "comments": [], "statusCheckRollup": [],
                "state": state, "isDraft": False,
                "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN",
                "baseRefName": "main", "mergedAt": merged_at, "labels": []}
    monkeypatch.setattr(agentctl, "_gh_pr_json", fake)

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    assert rc != 0
    err = capsys.readouterr().err
    assert "already" in err and "nothing to merge" in err


# --- refusal 3: a stale head (both APPROVEs at an older commit) ------------

def test_jcard_merge_refuses_a_stale_head_and_mints_nothing(
        agentctl, monkeypatch, tmp_path, capsys):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    _no_mint(agentctl, monkeypatch)
    head, old = "f" * 40, "a" * 40
    _trust_all_stamps(agentctl, monkeypatch)
    _fake_pr_view(agentctl, monkeypatch, head=head, rollup=[{"conclusion": "SUCCESS"}],
                 comments=[_stamp_comment(agentctl, "reviewer", old),
                           _stamp_comment(agentctl, "security-reviewer", old)])

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    assert rc != 0
    assert "stale" in capsys.readouterr().err


# --- refusal 4: GitHub's own expected-SHA mismatch (409) on the PUT --------

def test_jcard_merge_exits_nonzero_and_revokes_on_a_409_sha_mismatch(
        agentctl, monkeypatch, tmp_path, capsys):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    head = "f" * 40
    _approved_pr(agentctl, monkeypatch, head=head)
    _stub_admission(agentctl, monkeypatch)
    state = _stub_jcard_merge_mint(agentctl, monkeypatch, tmp_path)
    _stub_merge_put(agentctl, monkeypatch,
                    (409, {"message": "Head branch was modified. Review and try the merge again."}))

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    assert rc != 0
    assert "409" in capsys.readouterr().err
    assert state["revoked"] is True


# --- refusal 5: a required role past the plain round cap of 7 -------------

def test_jcard_merge_refuses_a_role_past_the_round_cap_and_mints_nothing(
        agentctl, monkeypatch, tmp_path, capsys):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    _no_mint(agentctl, monkeypatch)
    head = "f" * 40
    _approved_pr(agentctl, monkeypatch, head=head,
                rounds_by_role={"security-reviewer": 8})

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    assert rc != 0
    err = capsys.readouterr().err
    assert "security-reviewer" in err and "8" in err and "7" in err


def test_jcard_merge_proceeds_at_exactly_the_round_cap(
        agentctl, monkeypatch, tmp_path, capsys):
    """The same role, at exactly 7 rounds, does not trip the cap: the gate
    refuses only a count PAST 7, never AT 7."""
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    head = "f" * 40
    _approved_pr(agentctl, monkeypatch, head=head,
                rounds_by_role={"security-reviewer": 7})
    _stub_admission(agentctl, monkeypatch)
    state = _stub_jcard_merge_mint(agentctl, monkeypatch, tmp_path)
    calls = _stub_merge_put(agentctl, monkeypatch,
                            (200, {"merged": True, "sha": "c" * 40}))

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    assert rc == 0
    assert len(calls) == 1
    assert state["revoked"] is True


# --- success: the PUT carries the verdict's own head, and the token is -----
# revoked --------------------------------------------------------------------

def test_jcard_merge_success_carries_the_verdicts_head_and_revokes_the_token(
        agentctl, monkeypatch, tmp_path, capsys):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"], app_id="777777")
    head = "f" * 40
    _approved_pr(agentctl, monkeypatch, head=head)
    admission = _stub_admission(agentctl, monkeypatch)
    state = _stub_jcard_merge_mint(agentctl, monkeypatch, tmp_path, owner="example-org")
    merged_sha = "c" * 40
    calls = _stub_merge_put(agentctl, monkeypatch, (200, {"merged": True, "sha": merged_sha}))

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))

    assert rc == 0
    assert len(calls) == 1
    put = calls[0]
    assert put["method"] == "PUT"
    assert put["url"].endswith(f"/repos/{REPO}/pulls/5/merge")
    assert put["body"] == {"sha": head, "merge_method": "merge"}
    assert admission == [{"repo": REPO, "pr": 5, "head_sha": head,
                          "requester": "agentctl jcard-merge"}]
    assert state["revoked"] is True
    assert merged_sha in capsys.readouterr().out


# --- the Library's own merge/admission gate (CQ·534, E39) -------------------
#
# `cmd_jcard_merge` asks `POST /merge/admission` once its own three conditions
# hold, at the exact head it puts on the merge PUT, and refuses rather than
# merging on its own gate alone when the Library refuses or cannot be reached.

def test_jcard_merge_refuses_when_the_library_refuses_and_never_merges(
        agentctl, monkeypatch, tmp_path, capsys):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    head = "f" * 40
    _approved_pr(agentctl, monkeypatch, head=head)
    _no_mint(agentctl, monkeypatch)

    def never_requested(*a, **k):
        raise AssertionError("a Library refusal must stop before the merge PUT")
    monkeypatch.setattr(agentctl.GA, "request", never_requested)
    _stub_admission(agentctl, monkeypatch, answer={
        "approved": False, "reason": "review round cap exceeded", "head_sha": head,
        "enforced": True,
        "missing": [{"kind": "stamp", "role": "reviewer", "workflow": None,
                     "detail": "no APPROVE at this head", "retryable": False}]})

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    err = capsys.readouterr().err
    assert rc == 1
    assert "jcard-merge: refused" in err
    assert "review round cap exceeded" in err
    assert "stamp" in err and "reviewer" in err and "no APPROVE at this head" in err


def test_jcard_merge_refuses_when_the_library_is_unreachable_and_never_merges(
        agentctl, monkeypatch, tmp_path, capsys):
    import issue_client as IC
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    _approved_pr(agentctl, monkeypatch, head="f" * 40)
    _no_mint(agentctl, monkeypatch)

    def never_requested(*a, **k):
        raise AssertionError("an unreachable Library must stop before the merge PUT")
    monkeypatch.setattr(agentctl.GA, "request", never_requested)
    _stub_admission(agentctl, monkeypatch, answer=IC.MergeAdmissionError(
        "transport:TimeoutError", "timed out"))

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    err = capsys.readouterr().err
    assert rc == 2
    assert "could not ask the Library" in err and "timed out" in err


def test_jcard_merge_retryable_refusal_names_every_entry_and_the_rerun_note(
        agentctl, monkeypatch, tmp_path, capsys):
    """A `jcard-merge` refusal whose `missing` entries are all `retryable: true`
    means the Library's own check has not caught up to this head. It refuses at
    once, but must still name every entry and say a re-run may succeed once the
    head finishes reporting, the same wording `kb merge` uses."""
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    head = "f" * 40
    _approved_pr(agentctl, monkeypatch, head=head)
    _no_mint(agentctl, monkeypatch)

    def never_requested(*a, **k):
        raise AssertionError("a retryable refusal must stop before the merge PUT")
    monkeypatch.setattr(agentctl.GA, "request", never_requested)
    calls = _stub_admission(agentctl, monkeypatch, answer={
        "approved": False, "reason": "checks still pending", "head_sha": head,
        "enforced": True,
        "missing": [
            {"kind": "check_pending", "role": None, "workflow": "validate",
             "detail": "no conclusion yet", "retryable": True},
            {"kind": "check_pending", "role": None, "workflow": "unit-tests",
             "detail": "queued", "retryable": True}]})

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    err = capsys.readouterr().err
    assert rc == 1
    assert "validate" in err and "unit-tests" in err
    assert "may still finish reporting" in err and "re-run jcard-merge" in err
    assert calls == [{"repo": REPO, "pr": 5, "head_sha": head,
                      "requester": "agentctl jcard-merge"}]


def test_jcard_merge_never_asks_admission_when_its_own_gate_refuses(
        agentctl, monkeypatch, tmp_path, capsys):
    _allow_jcard_repo(tmp_path, monkeypatch, owners=["example-org"])
    _no_mint(agentctl, monkeypatch)
    head = "f" * 40
    _trust_all_stamps(agentctl, monkeypatch)
    _fake_pr_view(agentctl, monkeypatch, head=head, rollup=[{"conclusion": "SUCCESS"}],
                 comments=[_stamp_comment(agentctl, "reviewer", head,
                                          verdict="REQUEST_CHANGES"),
                           _stamp_comment(agentctl, "security-reviewer", head)])

    def never_asked(*a, **k):
        raise AssertionError("a FAIL verdict must never reach the Library")
    import issue_client as IC
    monkeypatch.setattr(IC, "check_merge_admission", never_asked)

    rc = agentctl.cmd_jcard_merge(_ns(pr=5, repo=REPO))
    assert rc == 1
