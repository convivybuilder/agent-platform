"""The Keel's pre-merge advice route (E5·1, issue_01M174ASV34JDW20XB01QN2CAG;
deck/decisions/0003).

Deck's Merge button asks the Keel whether a merge is clear before the press
(`POST /merge-advice`, destined `.bosun` in `ForwardingAllowlist.swift`,
served the same way `POST /merge-reports` is — see
`bosun_registration.handle_merge_advice`). The advice INFORMS and never
GATES (deck/decisions/0003): Deck draws `message` and never blocks or
retries the press on this route's answer, so nothing here ever needs to be
right under time pressure the way a gate would — only honest about what it
could and could not check within its own deadline.

Built from the pieces `bosun_merge_reconcile.py` already has for
`/merge-reports`, reused rather than duplicated: its certificate check
(`bosun_registration.handle_merge_advice` mirrors `handle_merge_report`'s own
minimal gate), its GitHub read (`bosun_merge_reconcile.confirm_merge_on_
github`, which this module calls unchanged), and its Library client
(`bosun_merge_reconcile._find_pr_open_issue`/`_merge_reconcile_token`, and
`issue_client.list_leases`). This route WRITES NOTHING, to the Library or to
GitHub: it never calls `issue_client.merge_reconcile`, never triggers the
post-merge hooks, and holds no operator credential — it only reads.

`process_merge_advice` is the route's whole body, in order:

  1. shape-validate the request (`validate_merge_advice_request`);
  2. read the Bosun's own narrowly-scoped Library credential (the same file
     `bosun_merge_reconcile._merge_reconcile_token` reads — `item.read` is
     all this route ever needs, and that credential already carries it);
  3. confirm the PR's CURRENT head on GitHub, within `GITHUB_READ_DEADLINE_S`
     — a read past its own deadline answers `github_unreachable`, never
     hangs the whole route out to `TLS_REQUEST_TIMEOUT_S`;
  4. compare that head against the head Deck sent: a mismatch answers
     `head_moved` before either of this route's own write-adjacent checks
     ever runs, since advice about a PR that has already moved under Deck's
     feet is advice about a different merge than the one Deck is about to
     press;
  5. find the `pr-open` item the PR links, within `LIBRARY_READ_DEADLINE_S`
     — no match answers `no_work_item` (NOT `clear`: "clear" means every
     check ran and passed, and a PR with no linked item had no prerequisite
     or lease check run on it at all);
  6. check whether the lease held over that item's own epic root — if
     any — was taken for a DIFFERENT item (`_lease_mismatch`): `lease_
     mismatch`;
  7. check the item's own `blocked` field (ADR-0074, the same local check
     `bosun_merge_reconcile._process_merge_report` makes): `blocked`;
  8. `clear`, once every one of the above has run and found nothing.

A read past its own deadline (step 3 or step 5) answers `github_
unreachable`/`library_unreachable` rather than letting the underlying
client's own, much longer timeout run out — `_call_with_deadline` wraps each
read in its own worker thread and answers on `GITHUB_READ_DEADLINE_S`/
`LIBRARY_READ_DEADLINE_S` alone. The item read inside step 5
(`issue_client.list_issues_by_state`, via `_find_pr_open_issue`) also takes
its own `deadline` and is given this same read's `LIBRARY_READ_DEADLINE_S`
(as an absolute `issue_client.deadline_in` timestamp), so that call gives up
on its own before `_call_with_deadline`'s outer wait would. `github_app.
request` (step 3) and `issue_client.list_leases` (step 5's second call)
expose no such parameter, so those two stay bounded only by `_call_with_
deadline`'s outer wait, each free to run to its own much longer timeout
(`github_app.request`'s hardcoded 30s; `issue_client`'s per-page `_TIMEOUT`)
once that wait gives up. Whichever way a read gives up, the worker thread
cannot be cancelled — there is no way to interrupt a blocking socket read
from the thread that is waiting on it — so a call still running past its
deadline is left to finish on its own; its result, whenever it arrives, is
simply never read.
"""
from __future__ import annotations

import concurrent.futures as cf
import os
import sys
from dataclasses import dataclass, field
from typing import Any

import bosun_merge_reconcile as BMR
import issue_client as IC

# Deck's ask names a repository, a pull request number and the head commit
# it read before offering the Merge press. Reuses `bosun_merge_reconcile`'s
# own shape regexes (`_REPO_RE`, `_PR_NUMBER_RE`, `_COMMIT_SHA_RE`) rather
# than a second copy of them — `pr` is "validated as /merge-reports
# validates it" by the Deck contract this route implements, and those three
# regexes are exactly what that validation is.
_REQUIRED_ADVICE_KEYS = frozenset({"repo", "pr", "head_sha"})

# Deck draws `message` verbatim; the contract caps it at 200 characters.
_MESSAGE_MAX_CHARS = 200

# Each read's own explicit wall-clock budget — kept well under the mTLS
# listener's own `TLS_REQUEST_TIMEOUT_S` so the two together still answer
# inside the ~5s Deck's Merge press can wait on. Configurable per-read,
# the same posture `bosun_registration.py`'s own per-connection timeouts
# take, for the same reason: a test exercises a deadline without sleeping
# for the production value.
GITHUB_READ_DEADLINE_S = float(os.environ.get("BOSUN_MERGE_ADVICE_GITHUB_DEADLINE_S", "2.5"))
LIBRARY_READ_DEADLINE_S = float(os.environ.get("BOSUN_MERGE_ADVICE_LIBRARY_DEADLINE_S", "2.0"))


def _cap_message(text: str) -> str:
    """Deck draws `message` verbatim and the contract caps it at 200
    characters — enforced here, once, rather than at every call site that
    builds one, so a reason added later cannot forget the cap."""
    return text[:_MESSAGE_MAX_CHARS]


class _DeadlineExceeded(RuntimeError):
    """A read's own explicit deadline (`GITHUB_READ_DEADLINE_S`/`LIBRARY_
    READ_DEADLINE_S`) elapsed before its worker thread returned an answer."""


def _call_with_deadline(fn, *args, deadline_s: float, **kwargs):
    """Runs `fn(*args, **kwargs)` on a worker thread and waits at most
    `deadline_s` for it, raising `_DeadlineExceeded` on a timeout. The
    worker is never joined here (`shutdown(wait=False)`): there is no way
    to cancel a blocking socket read from this thread, so a slow call is
    left to finish unread rather than making this function's own caller
    wait for it too."""
    pool = cf.ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(fn, *args, **kwargs)
        try:
            return future.result(timeout=deadline_s)
        except cf.TimeoutError:
            raise _DeadlineExceeded(f"no answer within {deadline_s:.1f}s") from None
    finally:
        pool.shutdown(wait=False)


def validate_merge_advice_request(body: object) -> tuple[dict[str, str], None] | tuple[None, str]:
    """Shape-checks Deck's advice ask: exactly `repo`, `pr` and `head_sha`,
    validated the same way `bosun_merge_reconcile.validate_report` validates
    `/merge-reports`' own `repo`/`pr`/`merge_commit_sha` — the Deck contract
    for this route says so explicitly ("`pr` ... validated as /merge-reports
    validates it"). Returns `({"repo", "pr", "head_sha"}, None)` on a good
    shape, `(None, "bad_request")` otherwise."""
    if not isinstance(body, dict) or not _REQUIRED_ADVICE_KEYS <= set(body):
        return None, "bad_request"
    repo = body.get("repo")
    pr = body.get("pr")
    head_sha = body.get("head_sha")
    if not isinstance(repo, str) or not BMR._REPO_RE.match(repo):
        return None, "bad_request"
    if not isinstance(pr, (str, int)) or isinstance(pr, bool):
        return None, "bad_request"
    pr_str = str(pr)
    if not BMR._PR_NUMBER_RE.match(pr_str):
        return None, "bad_request"
    if not isinstance(head_sha, str) or not BMR._COMMIT_SHA_RE.fullmatch(head_sha):
        return None, "bad_request"
    return {"repo": repo, "pr": pr_str, "head_sha": head_sha}, None


@dataclass(frozen=True)
class MergeAdviceOutcome:
    """The route's whole answer. `ok` is true whenever the Keel answered at
    all — `clear` is then the actual advice (true only once every check ran
    and passed), and `reason` names which check decided it, including
    `"clear"` itself. `ok` is false only when the Keel could not answer —
    `clear` is then always `None`, since there is no advice to give.
    `message` is plain text, already capped at 200 characters
    (`_cap_message`); `detail` carries whatever that reason's own typed
    fields are."""
    ok: bool
    reason: str
    message: str
    clear: bool | None = None
    detail: dict = field(default_factory=dict)


def _epic_root_for_item(item: dict[str, Any]) -> str | None:
    """The epic id `item`'s own lease would be rooted at, by the Library's
    own rule for what epic an item rolls up to (`cost_join._epic_for_item`'s
    own docstring: "an epic counts as itself; a non-epic with a parent
    counts under that parent ... syntactic on the item's own fields, not a
    walk of the parent chain"). `None` for an item with no parent and no
    epic type of its own — there is then no epic-rooted lease to compare
    against, so `_lease_mismatch` below correctly finds none."""
    if item.get("type") == "epic":
        item_id = item.get("id")
        return item_id if isinstance(item_id, str) else None
    parent_id = item.get("parent_id")
    return parent_id if isinstance(parent_id, str) and parent_id else None


def _lease_mismatch(item: dict[str, Any], leases: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Whether a LIVE lease is held over `item`'s own epic root but was
    taken for some OTHER item under that root — the read-only equivalent of
    the refusal `issue_client.merge_reconcile` would get back as 409
    `"held"` if this route ever called it (it never does). `None` when no
    live lease covers that root at all, or when the one that does was taken
    for `item` itself."""
    item_id = item.get("id")
    root_id = _epic_root_for_item(item)
    if root_id is None:
        return None
    at_root = [lease for lease in leases if lease.get("root_id") == root_id]
    if not at_root:
        return None
    if any(lease.get("taken_for") == item_id for lease in at_root):
        return None
    lease = at_root[0]
    return {
        "held": {"holder": lease.get("holder"), "item_id": lease.get("taken_for"),
                 "root_id": lease.get("root_id")},
        "attempted": {"item_id": item_id},
    }


def _read_library_for_advice(repo: str, pr_number: str,
                             tok: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The one Library-reading phase: find the `pr-open` item this PR links
    (`bosun_merge_reconcile._find_pr_open_issue`, given this same read's own
    `LIBRARY_READ_DEADLINE_S` as an absolute deadline so its underlying
    `issue_client.list_issues_by_state` call gives up on its own rather than
    running to its per-page timeout), and — only when one is found, since
    there is nothing to check a lease against otherwise — every live lease
    (`issue_client.list_leases`, which takes no `deadline` of its own). Run
    together under `_call_with_deadline`'s single `LIBRARY_READ_DEADLINE_S`
    budget, never two separately-bounded reads that could together exceed
    it."""
    deadline = IC.deadline_in(LIBRARY_READ_DEADLINE_S)
    item = BMR._find_pr_open_issue(repo, pr_number, tok=tok, deadline=deadline)
    if item is None:
        return None, []
    leases = IC.list_leases(state="live", tok=tok)
    return item, leases


def process_merge_advice(body: object) -> MergeAdviceOutcome:
    """The route's whole body — see the module docstring's eight steps.
    Never raises: every failure this function can name comes back as a
    `MergeAdviceOutcome` with `ok=False` and a `reason`, the same backstop
    shape `bosun_merge_reconcile.process_merge_report` already takes for
    `/merge-reports`, and for the same reason — an exception escaping to
    the HTTP handler is a route that fails open with no answer at all,
    rather than the honest "could not answer" this reports instead."""
    try:
        return _process_merge_advice(body)
    except Exception as e:
        print(f"bosun_merge_advice: an exception no specific catch named escaped "
              f"_process_merge_advice ({e.__class__.__name__}: {e}); refusing as "
              f"internal_error without forwarding this message", file=sys.stderr)
        return MergeAdviceOutcome(
            ok=False, reason="internal_error",
            message=_cap_message("an unexpected error occurred while preparing this advice"))


def _process_merge_advice(body: object) -> MergeAdviceOutcome:
    req, err = validate_merge_advice_request(body)
    if err:
        return MergeAdviceOutcome(
            ok=False, reason=err,
            message=_cap_message("the request body was not shaped as this route requires"))

    tok = BMR._merge_reconcile_token()
    if not tok:
        return MergeAdviceOutcome(
            ok=False, reason="credential_missing",
            message=_cap_message(f"no Library credential at {BMR.MERGE_RECONCILE_TOKEN_PATH}"))

    repo, pr_number, sent_head_sha = req["repo"], req["pr"], req["head_sha"]

    try:
        state = _call_with_deadline(
            BMR.confirm_merge_on_github, repo, pr_number, deadline_s=GITHUB_READ_DEADLINE_S)
    except _DeadlineExceeded:
        return MergeAdviceOutcome(
            ok=False, reason="github_unreachable",
            message=_cap_message(f"GitHub did not answer within {GITHUB_READ_DEADLINE_S:.1f}s"))
    except BMR.GitHubConfirmationError as e:
        return MergeAdviceOutcome(ok=False, reason="github_unreachable", message=_cap_message(str(e)))

    current_head = state.head_sha
    if current_head != sent_head_sha:
        return MergeAdviceOutcome(
            ok=True, clear=False, reason="head_moved",
            message=_cap_message(f"{repo}#{pr_number}'s head has moved since this advice was asked for"),
            detail={"read": sent_head_sha, "current": current_head})

    try:
        item, leases = _call_with_deadline(
            _read_library_for_advice, repo, pr_number, tok, deadline_s=LIBRARY_READ_DEADLINE_S)
    except _DeadlineExceeded:
        return MergeAdviceOutcome(
            ok=False, reason="library_unreachable",
            message=_cap_message(f"the Library did not answer within {LIBRARY_READ_DEADLINE_S:.1f}s"))
    except IC.IssueQueueUnavailable as e:
        return MergeAdviceOutcome(ok=False, reason="library_unreachable", message=_cap_message(str(e)))

    if item is None:
        return MergeAdviceOutcome(
            ok=True, clear=False, reason="no_work_item",
            message=_cap_message(f"no pr-open work item links {repo}#{pr_number}"))

    mismatch = _lease_mismatch(item, leases)
    if mismatch is not None:
        return MergeAdviceOutcome(
            ok=True, clear=False, reason="lease_mismatch",
            message=_cap_message("the lease held over the linked work item's root was taken for a different item"),
            detail=mismatch)

    if item.get("blocked"):
        return MergeAdviceOutcome(
            ok=True, clear=False, reason="blocked",
            message=_cap_message("the linked work item has unmet prerequisites"),
            detail={"prerequisites": item.get("prerequisites")})

    return MergeAdviceOutcome(
        ok=True, clear=True, reason="clear",
        message=_cap_message(f"{repo}#{pr_number} is clear to merge"))
