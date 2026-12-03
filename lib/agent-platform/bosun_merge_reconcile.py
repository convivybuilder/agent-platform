"""The Bosun's post-merge route (E5·2, issue_01M174AX9K2H8QDSYD3A8STB2A;
platform/contracts/library-protocol §6.9; deck/decisions/0001;
deck/decisions/0002).

Deck reports a merged pull request to the Bosun over the Individuator's
forwarding socket (`POST /merge-reports`, destined `.bosun` in
`ForwardingAllowlist.swift`) once it has merged it directly with the
operator's own GitHub credential (deck/decisions/0001, deck/decisions/0003).
The report carries no credential and nothing in it is trusted: it names a
repository, a pull request number and a merge commit, and this module's
whole job is to confirm that claim against GitHub itself before acting on
it, so a forged or mistaken report cannot close live work.

`process_merge_report` is the route's whole body, in order:

  1. shape-validate the report (`validate_report`);
  2. confirm the merge on GitHub, with the Bosun's own read
     (`confirm_merge_on_github`) — authenticating as the install's own
     GitHub App, the same posture `bin/pr-state-capture` and
     `bin/ci-result-capture` already take for their own reads, never the
     operator's `gh` login;
  3. find the `pr-open` item the merged pull request belongs to
     (`_find_pr_open_issue`) — and, when that item reads `blocked`
     (ADR-0074: its post-merge check is an unmet prerequisite), stop here
     and report it, never reaching step 4, so it stays `pr-open` until
     someone records a met verdict (CQ·694);
  4. call the Library's `POST /items/{id}/merge-reconcile`
     (`issue_client.merge_reconcile`), presenting the token read fresh from
     `MERGE_RECONCILE_TOKEN_PATH` — a credential minted for crew bosun
     alone, holding exactly `item.read` and `item.merge_reconcile`;
  5. on success, trigger the two named hooks below and record the merge.

A `held` answer is not retried from inside this module — `retry_merge_
reconcile` is the retry's whole body, left here for a later pass (a sweep,
analogous to `bin/issue-pr-reconcile`, that watches `lease_list` for the
named holder's lease to be released or dead) to call; see that function's
own docstring for what should call it.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from typing import Any

import builder_root as BR
import github_app as GA
import issue_client as IC
import merge_notice as MN

# Deck's report names a repository and a pull request number. No org pin
# (unlike bin/issue-pr-reconcile's own `_REPO_RE`, which refuses anything
# outside the convivy org): this wire is not convivy-specific, and the
# fixture tests exercise it against a synthetic owner/repo.
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_PR_NUMBER_RE = re.compile(r"^[0-9]+$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

_REQUIRED_REPORT_KEYS = frozenset({"repo", "pr", "merge_commit_sha"})

# Read-only: pull request metadata and the installation's own metadata,
# nothing else — the same scoping bin/pr-state-capture and
# bin/ci-result-capture already use for their own single-purpose GitHub
# reads. A bug that tried to write would be refused by GitHub itself.
_READ_ONLY_PERMISSIONS = {"pull_requests": "read", "metadata": "read"}

# The token-file credential minted for crew bosun alone (library-protocol
# §6.9: "a token-file credential minted for the Keel's merge-reconcile job
# alone ... holds item.read and item.merge_reconcile and nothing else").
# Resolved under the real account home, never $HOME, never an environment
# or flag override — a dispatched run's sandboxed home must not be able to
# redirect this read, the same posture every other trust-anchor path in
# this repo already takes (`builder_root.real_account_home`).
MERGE_RECONCILE_TOKEN_PATH = (
    BR.real_account_home() / ".orient-control" / "bosun-merge-reconcile-token")

# The `owner` field on the merge-reconcile write (library-protocol: "the
# caller's self-declared label, as on every item write; attribution only").
MERGE_RECONCILE_OWNER = "bosun-merge-reconcile"


def _merge_reconcile_token() -> str | None:
    """The merge-reconcile credential from MERGE_RECONCILE_TOKEN_PATH,
    stripped; None when the file is missing, unreadable, not valid UTF-8,
    empty or blank. Read fresh on every call, never cached.

    `read_text()` raises UnicodeDecodeError (a ValueError, not an OSError)
    on a non-UTF-8 file, and that exception's default message embeds the
    offending byte and its offset — a sliver of the credential file's own
    content. Caught here alongside OSError so an undecodable file is
    refused the same named way an unreadable one already is, by the call
    site naming only MERGE_RECONCILE_TOKEN_PATH, never reaching the
    internal_error boundary catch that would otherwise carry that content
    into the response (round 3 of #1158, security-reviewer finding)."""
    try:
        return MERGE_RECONCILE_TOKEN_PATH.read_text().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


@dataclass(frozen=True)
class MergeReportOutcome:
    """The route's whole answer. `ok` is true for a successful reconcile AND
    for `already_fixed` — both are "done" states, neither is a refusal.
    `reason` names what happened or what refused; `detail` carries whatever
    that reason's own typed fields are (both commits for a mismatch, the
    lease for `held`, the credential path for a missing one). `item_id` is
    set once the item is known, even on a later refusal (`held`), so a
    caller can log or retry against it."""
    ok: bool
    reason: str
    detail: dict = field(default_factory=dict)
    item_id: str | None = None


def validate_report(body: object) -> tuple[dict[str, str], None] | tuple[None, str]:
    """Shape-checks Deck's report: exactly `repo`, `pr` and
    `merge_commit_sha`, each a validly-shaped string (or, for `pr`, a
    string or int that reads as one). Returns `({"repo", "pr",
    "merge_commit_sha"}, None)` on a good shape, `(None, "malformed_body")`
    otherwise. Nothing here is trusted beyond its SHAPE — the content is
    checked against GitHub by `confirm_merge_on_github`, never against this
    function's say-so."""
    if not isinstance(body, dict) or not _REQUIRED_REPORT_KEYS <= set(body):
        return None, "malformed_body"
    repo = body.get("repo")
    pr = body.get("pr")
    merge_commit_sha = body.get("merge_commit_sha")
    if not isinstance(repo, str) or not _REPO_RE.match(repo):
        return None, "malformed_body"
    if not isinstance(pr, (str, int)) or isinstance(pr, bool):
        return None, "malformed_body"
    pr_str = str(pr)
    if not _PR_NUMBER_RE.match(pr_str):
        return None, "malformed_body"
    if not isinstance(merge_commit_sha, str) or not _COMMIT_SHA_RE.match(merge_commit_sha):
        return None, "malformed_body"
    return {"repo": repo, "pr": pr_str, "merge_commit_sha": merge_commit_sha}, None


class GitHubConfirmationError(RuntimeError):
    """GitHub could not be asked at all: no App, a bad key, an unreachable
    installation, or a non-200 answer to the pull-request read itself.
    Distinct from a clear "not merged" or "wrong commit" answer, neither of
    which is an error — both are this function's ordinary return value."""


@dataclass(frozen=True)
class GitHubMergeState:
    merged: bool
    merge_commit_sha: str | None = None
    merged_at: str | None = None
    merged_by: str | None = None
    # The PR's current head commit, read from the same GitHub payload
    # regardless of `merged` — bosun_merge_advice.py's pre-merge advice route
    # (E5·1) reads this to tell Deck whether the PR has moved since it was
    # asked to advise, which is exactly the one field this dataclass lacked
    # when it was built only for the post-merge confirmation.
    head_sha: str | None = None


def confirm_merge_on_github(repo: str, pr_number: str) -> GitHubMergeState:
    """The Bosun's own GitHub read (library-protocol §6.9: "the caller
    confirms the merge on GitHub before it calls" — here, the Bosun IS
    that caller, confirming what Deck reported). Authenticates as the
    install's own GitHub App (`github_app.installed_app()`), mirroring
    `bin/pr-state-capture`/`bin/ci-result-capture` end to end: a
    read-only installation token (`_READ_ONLY_PERMISSIONS`), never `gh`,
    never the operator's own login.

    Raises GitHubConfirmationError when GitHub cannot be asked at all, or
    when it answers but the pull-request body cannot be read as the shape
    this function needs (not JSON, not an object). A clear negative answer
    — not merged, or merged at a commit this function reports back for the
    caller to compare — is not an error."""
    try:
        app = GA.installed_app()
    except GA.Unreadable as e:
        raise GitHubConfirmationError(str(e)) from e
    problem = GA.key_problem(app.key_path, label="the install's GitHub App")
    if problem:
        raise GitHubConfirmationError(problem)
    try:
        jwt = GA.app_jwt(app.key_path, app.app_id)
    except GA.Unreadable as e:
        raise GitHubConfirmationError(str(e)) from e
    except OSError as e:
        # subprocess.run (app_jwt's own signer) can raise OSError — e.g. the
        # absolute openssl path is unexecutable — straight out of this call,
        # same class as the GA.request calls below (round 2 of #1158,
        # security-reviewer finding).
        raise GitHubConfirmationError(f"could not sign the App JWT: {e}") from e
    owner = repo.split("/", 1)[0]
    try:
        inst = GA.installation_for_owner(jwt, owner, label="the install's GitHub App")
        inst_id = str(inst.get("id") or "")
        if not inst_id:
            raise GA.Unreadable("the installation carries no id")
        gh_token = GA.installation_token(jwt, inst_id, permissions=_READ_ONLY_PERMISSIONS)
    except GA.Unreadable as e:
        raise GitHubConfirmationError(str(e)) from e
    except OSError as e:
        # GA.request (underlying both calls above) can raise OSError
        # (a transport failure, or ConnectionError on a truncated body)
        # uncaught, same as the pull-request GET below (round 2 of #1158,
        # security-reviewer finding).
        raise GitHubConfirmationError(
            f"the install's GitHub App installation lookup on {owner!r} failed ({e})") from e
    except ValueError as e:
        # GA.request's success path does not guard json.loads either (see
        # the pull-request GET's own comment below) — a 200 whose body is
        # not valid JSON raises here too.
        raise GitHubConfirmationError(
            f"the install's GitHub App installation lookup on {owner!r} response "
            f"could not be parsed ({e})") from e
    try:
        code, payload = GA.request("GET", f"{GA.API}/repos/{repo}/pulls/{pr_number}", gh_token, None)
    except OSError as e:
        raise GitHubConfirmationError(str(e)) from e
    except ValueError as e:
        # GA.request's success path (unlike its own HTTPError path) does not
        # guard json.loads: a 200 whose body is not valid JSON raises
        # json.JSONDecodeError (a ValueError) straight out of this call.
        raise GitHubConfirmationError(
            f"{repo}#{pr_number}: pull request response could not be parsed ({e})") from e
    if code != 200:
        raise GitHubConfirmationError(
            f"{repo}#{pr_number}: pull request could not be read ({code})")
    if not isinstance(payload, dict):
        raise GitHubConfirmationError(f"{repo}#{pr_number}: pull request response was not an object")
    head = payload.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    head_sha = head_sha if isinstance(head_sha, str) else None
    if not payload.get("merged"):
        return GitHubMergeState(merged=False, head_sha=head_sha)
    merge_commit_sha = payload.get("merge_commit_sha")
    merged_at = payload.get("merged_at")
    merged_by = payload.get("merged_by")
    merged_by_login = merged_by.get("login") if isinstance(merged_by, dict) else None
    return GitHubMergeState(
        merged=True,
        merge_commit_sha=merge_commit_sha if isinstance(merge_commit_sha, str) else None,
        merged_at=merged_at if isinstance(merged_at, str) else None,
        merged_by=merged_by_login if isinstance(merged_by_login, str) else None,
        head_sha=head_sha)


def _item_pr_ref(issue: dict[str, Any]) -> tuple[str, str] | None:
    """`(repo, number)` for an item's linked pull request, or None when
    unresolvable. Mirrors `bin/issue-pr-reconcile`'s own `pr_ref()` —
    `pr_repo`/`pr` preferred over the as-supplied `pr_url` — minus that
    function's convivy-org pin, for the same reason `_REPO_RE` above carries
    none. Reads both shapes the Library's two clients return (the loopback
    client's own `refs` dict, and `mcp-ops-server`'s flattened
    `pr_repo`/`pr`/`pr_url`), the same defence `pr_ref()`'s own docstring
    explains: reading only one shape is a silent no-op against the other."""
    refs = issue.get("refs")
    refs = refs if isinstance(refs, dict) else {}
    repo = issue.get("pr_repo") or refs.get("repo")
    number = issue.get("pr") or refs.get("pr")
    if isinstance(repo, str) and isinstance(number, (str, int)) and str(number).isdigit():
        return repo, str(number)
    url = issue.get("pr_url") or refs.get("url")
    if isinstance(url, str):
        m = re.match(r"^https://github\.com/([^/]+/[^/]+)/pull/(\d+)/?$", url.strip())
        if m:
            return m.group(1), m.group(2)
    return None


def _find_pr_open_issue(repo: str, pr_number: str, *, tok: str,
                        deadline: float | None = None) -> dict[str, Any] | None:
    """The `pr-open` item whose linked pull request is `repo#pr_number`, in
    full (so a caller can read `blocked`/`prerequisites` off it, not just
    its id), or None when no `pr-open` item names it.

    Scoped to `pr-open` only — once an item leaves that state there is
    nothing left for this route to reconcile, so a repeated report of an
    already-reconciled merge simply finds no match here (the work item's
    "a repeated report... changes nothing further"), rather than this
    function re-discovering it under a different state and re-asking the
    Library to reconcile it a second time.

    `deadline`, when given, is passed straight through to
    `issue_client.list_issues_by_state`'s own `deadline` parameter — an
    absolute `issue_client.deadline_in` timestamp bounding this read tighter
    than its per-page timeout. Left `None` (every caller before this
    parameter existed), the underlying call is made exactly as it was: no
    `deadline` keyword passed at all, unbounded overall.

    Raises issue_client.IssueQueueUnavailable, undisturbed, when the
    Library cannot be read — this function does not turn that into None,
    which would read as "no match" rather than "unknown"; its own caller,
    process_merge_report, is the one that converts it into a refusal."""
    kwargs = {"deadline": deadline} if deadline is not None else {}
    issues = IC.list_issues_by_state("pr-open", tok=tok, **kwargs)
    for issue in issues:
        ref = _item_pr_ref(issue)
        if ref == (repo, pr_number):
            return issue
    return None


def find_pr_open_item(repo: str, pr_number: str, *, tok: str) -> str | None:
    """The id of the `pr-open` item whose linked pull request is
    `repo#pr_number`, or None when no `pr-open` item names it. See
    `_find_pr_open_issue` for the full item and this function's own
    semantics (scoping, the IssueQueueUnavailable it leaves undisturbed)."""
    issue = _find_pr_open_issue(repo, pr_number, tok=tok)
    return issue.get("id") if issue else None


def trigger_post_merge_cleanup(*, item_id: str) -> None:
    """The cleanup deck/decisions/0001 gives the Bosun after a direct merge
    ("the Keel confirms the merge on GitHub with its own read before it ...
    triggers the cleanup"). That decision names no concrete mechanics —
    deliberately: it is "whatever cleanup the merge implies" — so this is a
    named hook for whoever builds that mechanics next, not an
    implementation. Logged rather than silent, so a caller can see it ran."""
    print(f"bosun_merge_reconcile: post-merge cleanup hook for item {item_id} "
          f"(deck/decisions/0001) — not yet implemented", file=sys.stderr)


def record_merge_for_ledger_and_course(*, item_id: str, merge_commit_sha: str) -> None:
    """The named hook for the bead's accounting and the Course's position
    (E5·2's own brief: "Leave a clearly named hook, not an implementation,
    for the bead's accounting and the Course's position"). Neither the
    ledger nor the Course's own machinery reaches this event yet
    (agent-platform/bead/agent-platform §6.2: "There is no ledger of any
    kind today"), so this is a named stub for whoever wires them, not an
    implementation."""
    print(f"bosun_merge_reconcile: ledger/Course hook for item {item_id} "
          f"(merge {merge_commit_sha}) — not yet implemented", file=sys.stderr)


def _outcome_from_merge_reconcile_response(
        item_id: str, merge_commit_sha: str, res: dict[str, Any]) -> MergeReportOutcome:
    status = res.get("status")
    if status == "ok":
        # The Library write (IC.merge_reconcile) has already succeeded by
        # this point. A failure in either hook below must not turn into an
        # exception that reaches process_merge_report's own last-resort
        # catch and gets reported as "nothing changed" — the write stands
        # either way, so this is logged and swallowed rather than raised
        # (round 2 of #1158, closing the class the two round-2 findings are
        # instances of).
        try:
            trigger_post_merge_cleanup(item_id=item_id)
            record_merge_for_ledger_and_course(item_id=item_id, merge_commit_sha=merge_commit_sha)
        except Exception as e:
            print(f"bosun_merge_reconcile: a post-merge hook raised for item {item_id} "
                  f"after the Library reconcile already succeeded "
                  f"({e.__class__.__name__}: {e}); the Library write stands", file=sys.stderr)
        return MergeReportOutcome(ok=True, reason="reconciled", item_id=item_id,
                                  detail={"item": res.get("item")})
    if status == "already_fixed":
        return MergeReportOutcome(ok=True, reason="already_fixed", item_id=item_id)
    if status == "held":
        return MergeReportOutcome(ok=False, reason="held", item_id=item_id,
                                  detail={"lease": res.get("lease")})
    if status == "blocked":
        # The Library's own refusal on the same condition the local check in
        # _process_merge_report already makes (CQ·694): the item's
        # prerequisites are unmet, so it stays pr-open and nothing was
        # written. Reported the same way whether this route caught it
        # locally before calling merge-reconcile, or the Library caught a
        # race where the item became blocked afterward — never
        # library_error, which would read as an unnamed failure rather than
        # the named refusal this is.
        return MergeReportOutcome(ok=False, reason="blocked", item_id=item_id,
                                  detail={"prerequisites": res.get("prerequisites")})
    return MergeReportOutcome(ok=False, reason="library_error", item_id=item_id, detail=res)


def process_merge_report(body: object) -> MergeReportOutcome:
    """The route's whole body — see the module docstring's five steps.
    Never raises: every failure this function can name comes back as a
    `MergeReportOutcome` with `ok=False` and a `reason`.

    Wraps `_process_merge_report` in a last-resort catch, for any exception
    the specific catches inside it miss (round 2 of #1158: two separate
    instances of this same gap — an AttributeError on a non-object Library
    body, an uncaught OSError/ValueError from the GitHub App token calls —
    were each found and closed at their own call site; this is the backstop
    for whatever the next one turns out to be). Everything this function
    writes to (the Library's `merge-reconcile` call) sits at the END of
    `_process_merge_report`'s own path and, by its own contract, never
    raises — and the two hooks that run after it are themselves guarded in
    `_outcome_from_merge_reconcile_response` — so an exception caught here
    can only have come from BEFORE any write, and this refusal is always a
    true "changes nothing", never a write reported as a no-op.

    The response detail carries only the exception's CLASS name, never its
    message. An exception the specific catches above missed is, by
    definition, one nobody has checked the message of — a non-UTF-8
    credential file's UnicodeDecodeError, say, embeds a byte of the
    credential file itself in its default message — so that text goes to
    stderr for whoever reads the logs, never into the outcome a caller
    across the mTLS boundary receives (round 3 of #1158, security-reviewer
    finding)."""
    try:
        return _process_merge_report(body)
    except Exception as e:
        print(f"bosun_merge_reconcile: an exception no specific catch named escaped "
              f"_process_merge_report ({e.__class__.__name__}: {e}); refusing as "
              f"internal_error without forwarding this message", file=sys.stderr)
        return MergeReportOutcome(
            ok=False, reason="internal_error",
            detail={"error": e.__class__.__name__})


def _process_merge_report(body: object) -> MergeReportOutcome:
    report, err = validate_report(body)
    if err:
        return MergeReportOutcome(ok=False, reason=err)

    tok = _merge_reconcile_token()
    if not tok:
        return MergeReportOutcome(
            ok=False, reason="credential_missing",
            detail={"path": str(MERGE_RECONCILE_TOKEN_PATH)})

    repo, pr_number, reported_commit = report["repo"], report["pr"], report["merge_commit_sha"]

    try:
        state = confirm_merge_on_github(repo, pr_number)
    except GitHubConfirmationError as e:
        return MergeReportOutcome(ok=False, reason="github_unreachable", detail={"error": str(e)})

    if not state.merged:
        return MergeReportOutcome(ok=False, reason="not_merged", detail={"repo": repo, "pr": pr_number})

    actual_commit = state.merge_commit_sha
    if actual_commit != reported_commit:
        return MergeReportOutcome(
            ok=False, reason="commit_mismatch",
            detail={"reported_merge_commit_sha": reported_commit,
                    "actual_merge_commit_sha": actual_commit})

    # The one pr-open lookup this route needs, made once here and handed to
    # enqueue_merge_notice below (round 1 of #1186, reviewer finding: calling
    # find_pr_open_item a second time inside enqueue_merge_notice re-read the
    # Library's pr-open list for every merge report). A library_unreachable
    # result is read as "no item in hand" (None) for the notice, the same way
    # _item_key itself reads that failure when it does this lookup alone.
    # Kept as the full item (not just its id) so the blocked check below can
    # read it off the one lookup this route already makes, rather than
    # looking the item up a second time just for its `blocked` field.
    try:
        item = _find_pr_open_issue(repo, pr_number, tok=tok)
        item_id = item.get("id") if item else None
        item_lookup_error: IC.IssueQueueUnavailable | None = None
    except IC.IssueQueueUnavailable as e:
        item = None
        item_id = None
        item_lookup_error = e

    # merge-notice plan slice S2 (issue_01M174AX9K2H8QDSYD3A8STB2A's sibling):
    # queue the crew's own notice now that GitHub has confirmed the merge,
    # regardless of what the pr-open lookup above finds — a repeated report
    # of an already-reconciled merge (no_matching_item) is still a confirmed
    # merge the opening crew wants to hear about. Never allowed to turn a
    # successful confirmation into a failed report: logged and swallowed,
    # the same posture the post-merge hooks below take on the Library write.
    try:
        notice_result = MN.enqueue_merge_notice(repo, int(pr_number), merge_state=state, pr_open_item=item_id)
    except Exception as e:
        print(f"bosun_merge_reconcile: enqueue_merge_notice raised for {repo}#{pr_number} "
              f"({e.__class__.__name__}: {e}); the merge report continues", file=sys.stderr)
    else:
        if notice_result.startswith("dropped:"):
            print(f"bosun_merge_reconcile: merge notice for {repo}#{pr_number} was "
                  f"{notice_result}", file=sys.stderr)

    if item_lookup_error is not None:
        return MergeReportOutcome(
            ok=False, reason="library_unreachable", detail={"error": str(item_lookup_error)})
    if item_id is None:
        return MergeReportOutcome(ok=False, reason="no_matching_item", detail={"repo": repo, "pr": pr_number})

    # A blocked item's post-merge check is an unmet prerequisite (ADR-0074):
    # the item must stay pr-open until someone records a met verdict, so
    # its PR merging must never reach the Library's merge-reconcile route at
    # all — mirroring the refusal bin/issue-pr-reconcile already makes for a
    # blocked item with a merged PR. The merge notice above has already gone
    # out regardless (CQ·694).
    if item.get("blocked"):
        return MergeReportOutcome(ok=False, reason="blocked", item_id=item_id,
                                  detail={"prerequisites": item.get("prerequisites")})

    pr_url = f"https://github.com/{repo}/pull/{pr_number}"
    res = IC.merge_reconcile(
        item_id, pr_url=pr_url, merge_commit_sha=actual_commit,
        merged_at=state.merged_at or "", merged_by=state.merged_by or "",
        owner=MERGE_RECONCILE_OWNER, tok=tok)
    return _outcome_from_merge_reconcile_response(item_id, actual_commit, res)


def retry_merge_reconcile(item_id: str, *, pr_url: str, merge_commit_sha: str,
                          merged_at: str, merged_by: str) -> MergeReportOutcome:
    """Re-issues the Library's merge-reconcile call for an item already
    found and already proven merged on GitHub, once the lease that
    answered `held` has been released or found dead (library-protocol
    §6.9: "a caller that receives held waits for that lease ... retries
    ... never on a timer"). Takes the exact proof fields the original
    report already confirmed on GitHub, rather than re-asking GitHub,
    since nothing about the merge itself can have changed while the lease
    was held.

    A LATER PASS SHOULD CALL THIS: a sweep, analogous to
    `bin/issue-pr-reconcile`, that walks items this route recorded as
    `held` (by `item_id` and the lease's `holder`, from the outcome
    `process_merge_report` returned) and calls `lease_list` for each named
    holder; this function is the retry's whole body. Nothing in this
    module schedules it."""
    tok = _merge_reconcile_token()
    if not tok:
        return MergeReportOutcome(
            ok=False, reason="credential_missing", item_id=item_id,
            detail={"path": str(MERGE_RECONCILE_TOKEN_PATH)})
    res = IC.merge_reconcile(item_id, pr_url=pr_url, merge_commit_sha=merge_commit_sha,
                             merged_at=merged_at, merged_by=merged_by,
                             owner=MERGE_RECONCILE_OWNER, tok=tok)
    return _outcome_from_merge_reconcile_response(item_id, merge_commit_sha, res)
