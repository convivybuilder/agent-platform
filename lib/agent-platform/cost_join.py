"""cost_join — reconstruct agentic session trees and join cost down each dispatch chain.

Every agent run leaves a run-dir under <root>/agent-runs/<date>/ with meta.json
(who/what/when + parent_run), cost.json (usd), and outcome.json (PRs/tests/files).
This module walks those dirs, rebuilds the parent->child forest, and rolls each tree
up into a *session*: a top-level dispatch and everything it spawned, with cost summed
across the whole chain. It is the shared foundation for both item-2 dashboard views
(ARCH-191 / ARCH-239): the /activity session-activity log and the cost-per-outcome
rollup on /cost-performance.

Two session shapes come out, because there are two ways a parent links to a child
(see ARCH-239's corpus map):

  • agentctl session — a `run-*` root (parent_run is null) plus its `run-*` descendants
    (orchestrator -> workers -> sub-workers). Fully captured: every node has its own
    run-dir + cost.json. This covers overnight drains and interactive agentctl spawns.

  • interactive session — a co session, keyed by its Claude session UUID. Its children
    are the `sub-*` dirs the SubagentStop hook emits (ARCH-239 piece 2), whose
    parent_run is that UUID. The co session's OWN main-loop cost is not in any run-dir
    (it lives in ~/.claude/projects), so an interactive session's total here is its
    captured subagents only — the orchestrator main-loop is a known gap (phase 2).

Cross-day note: a run started near midnight UTC lands in its start date's dir while its
children may spill into the next; build_sessions indexes one extra day past the window
on each side so a straddling tree stays whole, then selects sessions by their root's
start time.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path.home() / ".local" / "lib" / "agent-platform"))
import projects  # noqa: E402
import registry as R  # noqa: E402
import review_protocol as RP  # noqa: E402
import telemetry as T  # noqa: E402

RUNS_ROOT = T.RUNS_ROOT

# Where Claude Code keeps interactive co-session transcripts: one <uuid>.jsonl per
# session, under a dir whose name is the sanitized cwd. The co session's own
# main-loop cost lives only here (never a run-dir), so an interactive session's
# main-loop is reconstructed by parsing this transcript (ARCH-239 gap fix).
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

# Profiles whose runs are scheduled/autonomous rather than interactive, used to infer
# `origin` when an older meta.json predates the explicit origin field.
_SCHEDULED_PROFILES = {"overnight", "full_monty", "scheduled"}

# A ~/.claude/projects dir is a registered product's co-session transcript dir when its
# sanitized-cwd name carries this marker (every product lives under <root>/...). The
# main-loop-only discovery scan in build_sessions uses it to find co sessions whose cost
# lives only in their transcript (they dispatched no captured children), while skipping
# worktree dirs (dispatched workers) and agent-runs sidecars. A substring marker (not a
# $HOME-derived absolute prefix) keeps the scan portable across machines and test HOMEs.
# The scan bounds itself by transcript mtime so the corpus-wide walk stays affordable at
# the 15-min producer cadence (the concern ARCH-241 flagged), replacing the old PA-only
# allowlist: every product's interactive main-loop cost now surfaces.
_CONVIVY_DIR_MARKER = "convivy"


def parse_iso(s: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp, tolerating a trailing Z and fractional seconds.

    meta timestamps come in two flavours: `2026-06-03T08:00:01Z` (agentctl) and
    `2026-06-24T21:56:38.643Z` (the SubagentStop hook). Both must round-trip."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _duration_s(meta: dict) -> float | None:
    started, ended = parse_iso(meta.get("started_at")), parse_iso(meta.get("ended_at"))
    if not started or not ended:
        return None
    return max(0.0, (ended - started).total_seconds())


def _infer_origin(meta: dict) -> str:
    origin = meta.get("origin")
    if origin:
        return origin
    if meta.get("profile") in _SCHEDULED_PROFILES:
        return "scheduled"
    return "interactive"


def _files_changed(outcome: dict) -> int:
    return sum(
        len(outcome.get(k) or [])
        for k in ("files_added", "files_modified", "files_deleted")
    )


def _usd_fields(priced_usd, unpriced_models: list[str], cost_missing: bool = False) -> dict:
    """The `usd` + unmeasured marker every node carries.

    A node with no usable cost record (`cost_missing`: a run still in flight, or a
    cost.json that is missing, unparseable, not a JSON object, or has a usd that is absent,
    not a number, negative or non-finite) or with any model `resolve_pricing` could not
    price has `usd: None`
    (nothing may sum it as zero). `cost_missing` says which of the two
    it is, and `unpriced_models` names the unpriced models; `priced_usd` keeps the
    dollars that were priced, a floor for a total. A recorded, fully priced node
    carries `usd` as a float, `cost_missing` False and an empty `unpriced_models`."""
    p = round(float(priced_usd or 0.0), 6)
    if cost_missing or unpriced_models:
        return {"usd": None, "priced_usd": p, "unpriced_models": list(unpriced_models),
                "cost_missing": cost_missing}
    return {"usd": p, "priced_usd": p, "unpriced_models": [], "cost_missing": False}


def node_usd_floor(n: dict) -> float:
    """A node's dollars for a total: `usd`, or the priced floor when unmeasured.
    Only for a sum that also carries the unmeasured marker; never display this
    alone for a node with `unpriced_models`."""
    return n["usd"] if n.get("usd") is not None else float(n.get("priced_usd") or 0.0)


def _usable_cost(cost) -> bool:
    """Whether a cost.json record can be summed: a JSON object whose usd is a finite number
    at or above zero. The run always writes a top-level usd, so a missing or null one
    is a damaged or hand-made record, not a measured $0. json.loads accepts NaN and
    Infinity, so a negative or non-finite usd is not a measurement either."""
    if not isinstance(cost, dict):
        return False
    usd = cost.get("usd")
    # type(), not isinstance(): isinstance(True, int) holds, and a JSON boolean is not a sum.
    # type(None) is not in the tuple, so a missing or null usd fails here too.
    return type(usd) in (int, float) and math.isfinite(usd) and usd >= 0


def load_node(run_dir: Path) -> dict | None:
    """Read one run-dir into a flat node dict. Returns None for a dir with no meta.

    DO NOT rely on this to keep `co-*` dirs out of the corpus. It used to say the
    None covered "a co-* sidecar", which stopped being true when WS1.2 gave co
    sessions an identity record: a `co-<uuid>` dir now HAS a meta.json, and this
    function called on one returns a node.

    What keeps them out is the NAME FILTER in `index_nodes()` (`run-`/`sub-` only)
    and the three `startswith("run-")` walks in `budget.py`. A co session's spend
    is represented exactly once, by `co_main_loop_node()` reading the transcript;
    admitting the dir as well would double-count every interactive session.
    Pinned by `test_a_co_session_record_never_enters_the_corpus`.
    """
    try:
        meta = T.read_meta(run_dir)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if not meta:
        return None
    cost_missing = False
    # ValueError covers JSONDecodeError and UnicodeDecodeError: a cost.json cut off or
    # written as non-UTF-8 is unmeasured, the same as one that is missing.
    try:
        cost = T.read_cost(run_dir)
    except (FileNotFoundError, ValueError):
        cost = None
    if not _usable_cost(cost):
        cost, cost_missing = {}, True
    try:
        outcome = T.read_outcome(run_dir)
    except (FileNotFoundError, json.JSONDecodeError):
        outcome = {}

    name = run_dir.name
    kind = "sub" if name.startswith("sub-") else "run"
    by_model = cost.get("by_model") or {}
    unpriced = sorted(m for m, v in by_model.items() if v.get("unpriced"))
    turns = None
    if kind == "sub":
        try:
            turns = json.loads((run_dir / "subagent.json").read_text()).get("turns")
        except (FileNotFoundError, json.JSONDecodeError, AttributeError):
            turns = None

    # The real "a PR was opened" signal is pr-link.json (agentctl pr-open), not
    # outcome.json["prs_opened"] (empty in practice). This is the outcome key for
    # the cost-per-outcome rollup (View A).
    pr_url = pr_number = None
    try:
        pl = json.loads((run_dir / "pr-link.json").read_text())
        pr_url, pr_number = pl.get("pr_url"), pl.get("pr_number")
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    return {
        "run_id": name,
        "kind": kind,
        "dir": str(run_dir),
        "date": run_dir.parent.name,
        "agent": meta.get("agent") or "?",
        "task": meta.get("task") or "",
        "label": meta.get("label"),
        "model": meta.get("model") or "?",
        "product": _canonical_product(meta.get("repo")),
        "origin": _infer_origin(meta),
        "profile": meta.get("profile") or "",
        "parent_run": meta.get("parent_run"),
        "co_session": meta.get("co_session"),
        "overnight_wave": meta.get("overnight_wave"),
        # The work item the dispatch named (`--issue`), the PR a `--pr` dispatch aimed
        # at, the raw repo that PR number is scoped to, and the billing lane. Read by
        # build_item_costs; `repo` stays raw because product is a display bucket.
        "issue": meta.get("issue"),
        "pr": meta.get("pr"),
        "repo": meta.get("repo") or "",
        # A reviewer run's own posted verdict/pinned commit (`review-post`'s
        # `T.update_meta`), and the trial arm a dispatch named (`--trial`,
        # the model-fit plan's step 2) — read here so `build_outcome_table`
        # can join a work item to the reviewer runs aimed at its PR without
        # a second pass over the run directories.
        "review_verdict": meta.get("review_verdict") or None,
        "review_sha": meta.get("review_sha") or None,
        "trial": meta.get("trial") or None,
        "billing_source": meta.get("billing_source") or "unknown",
        "worktree": meta.get("worktree") or "",
        "started_at": meta.get("started_at"),
        "ended_at": meta.get("ended_at"),
        "duration_s": _duration_s(meta),
        **_usd_fields(cost.get("usd"), unpriced, cost_missing=cost_missing),
        "cost_source": cost.get("cost_source") or "anthropic_cli",
        "models": {m: (None if v.get("unpriced") else round(float(v.get("usd") or 0.0), 6))
                   for m, v in by_model.items()},
        "turns": turns,
        "exit_status": outcome.get("exit_status") or ("running" if not cost else "unknown"),
        "prs_opened": outcome.get("prs_opened") or [],
        "pr_url": pr_url,
        "pr_number": pr_number,
        "tests_run": outcome.get("tests_run"),
        "tests_passed": outcome.get("tests_passed"),
        "files_changed": _files_changed(outcome),
        # Subscription quota while this run executed (ARCH-442). Carried through
        # so a spend view can say whether a day was inside the plan — the dollar
        # figures beside them are API-RATE ESTIMATES on subscription usage and
        # cannot answer that. `None` means the run reported no quota at all,
        # which is different from `False`, and a consumer must keep them apart.
        #
        # ACCOUNT-WIDE, NOT PER-RUN. The window belongs to the subscription, so
        # this says the account was in overage while the run executed, never that
        # this run's dollars came out of credits. A per-run cost column beside a
        # per-account flag invites exactly that misreading; label it.
        "overage_seen": outcome.get("overage_seen"),
        "peak_utilization": outcome.get("peak_utilization"),
        "rate_limit_status": outcome.get("rate_limit_status"),
    }


def _canonical_product(product: str | None) -> str:
    """Collapse a raw repo/product string to its canonical product bucket,
    via the registry's own curated fold table (`projects.cost_fold_map()`):
    a unit's own `cost_fold_aliases` strings fold to that unit's `display`.
    This used to hand-maintain its own copy of that table — an umbrella
    directory's handful of per-property repos, a product's legacy slugs
    across a rename, a retired crew's alias onto the crew that inherited its
    work — which is exactly the kind of scattered list `projects.py`'s module
    docstring names and `cost_fold_map()` replaces; the project registry is
    where a fold like that is recorded now, in a unit's own
    `cost_fold_aliases`. A raw string with no fold is its own bucket — which
    is every registered unit's own slug by default, unchanged from before
    this read moved to the registry; a unit whose `display` is absent from
    agent-activity-report's `_PUBLIC_TASK_PRODUCTS` stays data-local, so
    task/label remain redacted on the shared surface for it.

    A registry that cannot be read degrades to no fold at all (every raw
    string is its own bucket) rather than raising: a cost report with
    un-folded buckets is still useful, and this is report-only code no run's
    outcome depends on."""
    p = product or "?"
    try:
        fold = projects.cost_fold_map()
    except OSError as e:
        print(f"cost_join: cost_fold_map() could not read the registry "
              f"({e}); reporting {p!r} unfolded.", file=sys.stderr)
        return p
    return fold.get(p, p)


def _resolve_product(cwd: str | None) -> str:
    """The product for a co session's cwd, resolving a worktree back to its primary
    repo via `git --git-common-dir` (same rule as the SubagentStop hook). Falls back
    to the cwd basename, then '?'. Used to give a main-loop-only session (ARCH-243
    discovery below) a real product instead of leaving it '?'."""
    if not cwd:
        return "?"
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            common = Path(out.stdout.strip())
            if not common.is_absolute():
                common = (Path(cwd) / common).resolve()
            if common.parent.name:
                return common.parent.name
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(cwd).name or "?"


def _uuid_transcript(uuid: str) -> Path | None:
    """The ~/.claude/projects/<sanitized-cwd>/<uuid>.jsonl transcript for a session
    UUID, or None if pruned. The parent dir name is the sanitized cwd, which is how
    _is_worker_session tells a real co session (product root) from a dispatched
    worker (a `.../worktrees/...` cwd)."""
    return next(iter(CLAUDE_PROJECTS.glob(f"*/{uuid}.jsonl")), None)


def _is_worker_session(uuid: str) -> bool:
    """True if this UUID is a dispatched worker, not a co session the operator drove.

    A worker (a co's reviewer/coder, a crew-prefixed agent) runs in a git worktree, so its
    transcript dir is a sanitized `.../worktrees/...` path. Its Task subagents stamp
    parent_run=<worker UUID>, which would otherwise surface the worker as a phantom
    top-level `interactive` session with a garbage product (the worktree basename).
    The worker's own cost is already captured in its run-dir node inside the real
    session tree, so we drop the phantom row. (Its Task-subagents' cost is not
    re-nested under the worker — a known small-$ gap tracked for the run-id⇄UUID
    join; better than mis-attributing it to a bogus product.)"""
    t = _uuid_transcript(uuid)
    return t is not None and "worktrees" in t.parent.name


def co_main_loop_node(uuid: str) -> dict | None:
    """Reconstruct an interactive co session's OWN main-loop cost from its transcript.

    The co session's main-loop turns (the orchestrator's Opus reasoning) leave no
    run-dir — only ~/.claude/projects/<sanitized-cwd>/<uuid>.jsonl. This sums the
    per-turn `usage` across that transcript the same way the SubagentStop hook sums a
    subagent's, prices it via telemetry.cost_from_usage, and returns a depth-0 node so
    an interactive session shows main-loop + workers (no double-count: subagent usage
    lives in the subagents' own transcripts, not the parent's). Returns None if no
    transcript is found (e.g. a session whose store was pruned)."""
    tpath = _uuid_transcript(uuid)
    if tpath is None:
        return None

    usage_by_model: dict[str, dict[str, int]] = {}
    turns = 0
    first_ts = last_ts = None
    cwd = None
    dedup = T.UsageDedup()
    try:
        lines = tpath.read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = rec.get("timestamp")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts
        cwd = cwd or rec.get("cwd")
        if rec.get("type") != "assistant":
            continue
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        model = msg.get("model")
        u = msg.get("usage")
        # Skip synthetic/interrupt turns (model "<synthetic>") — no real usage.
        if not model or model.startswith("<") or not isinstance(u, dict):
            continue
        # Claude Code writes the same assistant response into the transcript more
        # than once — same message.id + requestId, byte-identical usage (up to 4x
        # in a long session). Summing every occurrence double-counts, so an
        # interactive co main-loop reads ~2x its real cost (a $215 session reconciled
        # to $112 deduped, ARCH-383). ccusage — the pricer /spending uses — dedupes
        # on this key, so match it; T.UsageDedup is the shared implementation
        # every summing site uses rather than each hand-rolling this `seen` set.
        if dedup.is_duplicate(msg.get("id"), rec.get("requestId")):
            continue
        turns += 1
        acc = usage_by_model.setdefault(model, {})
        for k in ("input_tokens", "output_tokens",
                  "cache_read_input_tokens", "cache_creation_input_tokens"):
            acc[k] = acc.get(k, 0) + int(u.get(k, 0) or 0)
        # TTL breakdown (1h vs 5m cache writes), when the turn's usage carries
        # one — Claude Code on a subscription writes at the 1-hour TTL, and
        # T.cost_from_usage needs this to price it at the 1-hour rate instead
        # of the 5-minute rate `cache_creation_input_tokens` alone implies.
        cc = u.get("cache_creation")
        if isinstance(cc, dict):
            acc_cc = acc.setdefault("cache_creation", {})
            for k in ("ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens"):
                acc_cc[k] = acc_cc.get(k, 0) + int(cc.get(k, 0) or 0)

    if not usage_by_model:
        return None
    priced = T.cost_from_usage(usage_by_model, where=f"session {uuid}")
    priced_usd = sum(v["usd"] for v in priced.values() if v.get("usd") is not None)
    unpriced = sorted(m for m, v in priced.items() if v.get("unpriced"))
    models = {m: v["usd"] for m, v in priced.items()}
    started = first_ts
    ended = last_ts
    dur = None
    s, e = parse_iso(started), parse_iso(ended)
    if s and e:
        dur = max(0.0, (e - s).total_seconds())
    # The busiest model is the main-loop model (Opus); label the node with it.
    main_model = max(priced.items(), key=lambda kv: kv[1]["tokens_out"])[0] if priced else "?"

    return {
        "run_id": f"co-{uuid[:8]}",
        "kind": "co",
        "dir": str(tpath),
        "date": tpath.parent.name,
        "agent": "co-main-loop",
        "task": "Interactive co session main loop",
        "label": "main loop",
        "model": main_model,
        "product": _canonical_product(_resolve_product(cwd)),
        "origin": "interactive",
        "profile": "co",
        "parent_run": None,
        "started_at": started,
        "ended_at": ended,
        "duration_s": dur,
        **_usd_fields(priced_usd, unpriced),
        "cost_source": "estimate_fallback",
        "models": models,
        "turns": turns,
        "exit_status": "completed",
        "prs_opened": [],
        "pr_url": None,
        "pr_number": None,
        "tests_run": None,
        "tests_passed": None,
        "files_changed": 0,
        "depth": 0,
    }


def _date_dirs(start: datetime, end: datetime) -> list[Path]:
    """The agent-runs date dirs spanning [start, end), padded one day each side so a
    tree that straddles a UTC midnight stays whole. Date dirs are named by local day
    (telemetry.platform_day), so pad in calendar days, not UTC."""
    lo = (start - timedelta(days=1)).date()
    hi = (end + timedelta(days=1)).date()
    out = []
    d = lo
    while d <= hi:
        p = RUNS_ROOT / d.isoformat()
        if p.is_dir():
            out.append(p)
        d += timedelta(days=1)
    return out


def index_nodes(start: datetime, end: datetime, *,
                node_filter: Callable[[dict], bool] | None = None) -> dict[str, dict]:
    """Build {run_id: node} across the padded date window.

    `node_filter`, when given, is checked against each node right after
    `load_node` builds it and before it enters the returned dict — a node it
    refuses is invisible to every caller downstream, never filtered out of an
    already-summed total. `build_item_costs` and `build_outcome_table` thread
    their own `node_filter` through to here rather than filtering their own
    output, which is how a caller (`bin/keel-goals efficiency`, E3·2) scopes
    every count and sum in both to one entity's own runs."""
    nodes: dict[str, dict] = {}
    for day in _date_dirs(start, end):
        for p in day.iterdir():
            if not p.is_dir():
                continue
            if not (p.name.startswith("run-") or p.name.startswith("sub-")):
                continue
            if p.name in nodes:
                continue
            node = load_node(p)
            if node is None:
                continue
            if node_filter is not None and not node_filter(node):
                continue
            nodes[node["run_id"]] = node
    return nodes


def _aggregate(nodes: list[dict]) -> dict:
    """Roll a flat list of session nodes into models{}, total_usd, prs, status.

    `total_usd` sums the priced dollars, so with any `unpriced_models` it is a
    floor; it is None when nothing was priced at all, never $0 for spend nobody
    measured. Callers show `unpriced_models` beside it."""
    models: dict[str, float | None] = {}
    total = 0.0
    prs: list = []
    unpriced: set[str] = set()
    for n in nodes:
        total += node_usd_floor(n)
        unpriced.update(n.get("unpriced_models") or [])
        for m, u in n["models"].items():
            if u is None:
                models.setdefault(m, None)
            else:
                models[m] = round((models.get(m) or 0.0) + u, 6)
        prs.extend(n["prs_opened"])
    total = round(total, 6)
    return {
        "total_usd": None if unpriced and total == 0.0 else total,
        "unpriced_models": sorted(unpriced),
        "models": models,
        "prs_opened": prs,
    }


def _span(nodes: list[dict]) -> tuple[str | None, str | None, float | None]:
    starts = [parse_iso(n["started_at"]) for n in nodes if n["started_at"]]
    ends = [parse_iso(n["ended_at"]) for n in nodes if n["ended_at"]]
    s = min(starts) if starts else None
    e = max(ends) if ends else None
    dur = (e - s).total_seconds() if (s and e) else None
    return (
        s.isoformat().replace("+00:00", "Z") if s else None,
        e.isoformat().replace("+00:00", "Z") if e else None,
        dur,
    )


def build_sessions(start: datetime, end: datetime) -> list[dict]:
    """Reconstruct session trees whose root started in [start, end).

    Returns a list of session dicts, newest root first. Each session carries a
    flattened `nodes` list (with `depth`) for the drill-down view."""
    nodes = index_nodes(start, end)

    # children map for run-* trees; UUID buckets for sub-* (interactive) sessions;
    # wave buckets for ARCH-268 phase-split nights.
    run_children: dict[str, list[str]] = {}
    interactive: dict[str, list[str]] = {}
    waves: dict[str, list[str]] = {}
    run_roots: list[str] = []

    for run_id, n in nodes.items():
        parent = n["parent_run"]
        if n["kind"] == "sub":
            # parent is a co session UUID; no run-dir matches it.
            interactive.setdefault(parent or "?", []).append(run_id)
        elif parent is not None and parent in nodes:
            run_children.setdefault(parent, []).append(run_id)
        elif n.get("co_session"):
            # An interactive `agentctl spawn` from a co session (reviewer/coder/
            # security-reviewer): no parent_run (the co main-loop is a transcript,
            # not a run-dir), but it stamped its co UUID. Nest it under that co
            # session alongside the captured Task subagents instead of orphaning
            # it as a top-level row (operator 2026-06-27).
            interactive.setdefault(n["co_session"], []).append(run_id)
        elif n.get("overnight_wave"):
            # A phase-split stage agent (triage/fix-drain/verify/digest): the bash
            # launcher is not a co session, so it has no parent_run and no
            # co_session, but it stamped the night's wave key. Nest all of one
            # night's stage runs under one synthetic "overnight night" row instead
            # of orphaning each as its own top-level row (ARCH-268 canary follow-up).
            waves.setdefault(n["overnight_wave"], []).append(run_id)
        else:
            run_roots.append(run_id)  # top-level agentctl run (or orphaned root)

    def collect(root_id: str) -> list[dict]:
        """DFS the run-* subtree rooted at root_id, tagging each node with depth."""
        out: list[dict] = []
        stack = [(root_id, 0)]
        seen: set[str] = set()
        while stack:
            rid, depth = stack.pop()
            if rid in seen or rid not in nodes:
                continue
            seen.add(rid)
            node = dict(nodes[rid], depth=depth)
            out.append(node)
            for child in run_children.get(rid, []):
                stack.append((child, depth + 1))
        return out

    sessions: list[dict] = []

    # Orphaned overnight workers: a close-loop / cycle-2 re-dispatch fires after the
    # orchestrator run ended, in an env without AGENT_WAVE or the orchestrator's
    # AGENTCTL_RUN_ID, so it carries no parent_run/co_session/overnight_wave and would
    # land here as its own top-level row (operator 2026-06-30: "Close-loop mode for PR #706"
    # showing standalone). A scheduled-origin run root that dispatched nothing — a leaf,
    # unlike an orchestrator, which has children — is such an orphan; group these by
    # (product, local day) into one synthetic follow-up row per product-night, mirroring
    # the wave synthesis below. Stamping the wave at dispatch is the real fix (tracked
    # ARCH follow-up); this keeps the dashboard correct meanwhile and is robust to any
    # future orphaning.
    orphan_workers: dict[tuple[str, str], list[str]] = {}
    real_roots: list[str] = []
    for root_id in run_roots:
        n = nodes[root_id]
        if n["origin"] == "scheduled" and root_id not in run_children:
            orphan_workers.setdefault((n["product"], n["date"]), []).append(root_id)
        else:
            real_roots.append(root_id)

    # agentctl sessions: one per run-* root.
    for root_id in real_roots:
        root = nodes[root_id]
        rs = parse_iso(root["started_at"])
        if rs is None or not (start <= rs < end):
            continue
        tree = collect(root_id)
        agg = _aggregate(tree)
        s, e, dur = _span(tree)
        sessions.append({
            "session_id": root_id,
            "kind": "agentctl",
            "root_run_id": root_id,
            "origin": root["origin"],
            "product": root["product"],
            "agent": root["agent"],
            "label": root["label"] or _short_task(root["task"]),
            "task": root["task"],
            "model": root["model"],
            "started_at": s or root["started_at"],
            "ended_at": e,
            "duration_s": dur if dur is not None else root["duration_s"],
            "worker_count": max(0, len(tree) - 1),
            "status": root["exit_status"],
            "main_loop_captured": True,
            **agg,
            "nodes": sorted(tree, key=lambda x: (x["depth"], x.get("started_at") or "")),
        })

    # Synthetic per-(product, night) row grouping each night's orphaned follow-up
    # workers, so they read as one overnight follow-up instead of a scatter of
    # standalone "Close-loop mode for PR #N" rows.
    for (product, day), rids in orphan_workers.items():
        tree = [dict(nodes[r], depth=0) for r in rids]
        s, e, dur = _span(tree)
        rs = parse_iso(s)
        if rs is None or not (start <= rs < end):
            continue
        agg = _aggregate(tree)
        sessions.append({
            "session_id": f"overnight-followup:{product}/{day}",
            "kind": "overnight",
            "root_run_id": None,
            "origin": "scheduled",
            "product": product,
            "agent": "overnight-followup",
            "label": f"overnight follow-up · {product} · {day}",
            "task": f"Overnight close-loop / re-review follow-ups ({product}, {day})",
            "model": next((node.get("model") for node in tree
                           if node.get("model") and node.get("model") != "?"), "?"),
            "started_at": s,
            "ended_at": e,
            "duration_s": dur,
            "worker_count": len(tree),
            "status": "scheduled",
            "main_loop_captured": False,
            **agg,
            "nodes": sorted(tree, key=lambda x: x.get("started_at") or "", reverse=True),
        })

    # interactive sessions: one per co session UUID. The co main-loop cost is
    # reconstructed from the session transcript (ARCH-239 gap fix); the captured
    # Task subagents are its children.
    for uuid, child_ids in interactive.items():
        # A dispatched worker (its Task subagents stamped parent_run=<worker UUID>) is
        # not a co session the operator drove — drop it so it doesn't surface as a phantom
        # top-level row with a worktree-basename product (#3b). The worker's own cost
        # already lives in its run-dir node inside the real session tree.
        if _is_worker_session(uuid):
            continue
        kids: list[dict] = []
        for c in child_ids:
            if c not in nodes:
                continue
            if nodes[c]["kind"] == "sub":
                kids.append(dict(nodes[c], depth=1))
            else:
                # An interactive agentctl spawn — collect it and any run-* subtree
                # it dispatched, offset one level under the co main-loop (depth 0).
                kids.extend(dict(sub, depth=sub["depth"] + 1) for sub in collect(c))
        main_loop = co_main_loop_node(uuid)
        if not kids and main_loop is None:
            continue
        # SDK-worker case #3b misses via transcript-location: a crew-prefixed agent keyed by
        # an `agent-<hex>` id leaves no product-root `<uuid>.jsonl`, so main_loop is
        # None. If every captured child is a Task subagent that ran in a git worktree,
        # this is a dispatched worker, not a co session the operator drove — suppress the phantom
        # row (a real co's Task subagents run in its product-root cwd, never a worktree).
        sub_kids = [k for k in kids if k.get("kind") == "sub"]
        if (main_loop is None and sub_kids and len(sub_kids) == len(kids)
                and all("/worktrees/" in (k.get("worktree") or "") for k in sub_kids)):
            continue
        # Product = the co's OWN cwd-resolved product (authoritative), not a child's.
        # A child that ran in a worktree carried a worktree-basename product before the
        # hook fix, and picking the first such child mislabeled the whole session (a crew's
        # co with crew-prefixed subagents showed product `agent-<hex>`). Prefer the main loop;
        # fall back to the kids' majority product when the transcript is pruned.
        if main_loop is not None and main_loop["product"] not in ("?", None):
            product = main_loop["product"]
        else:
            cand = [k["product"] for k in kids if k["product"] not in ("?", None)]
            product = Counter(cand).most_common(1)[0][0] if cand else "?"
        tree = list(kids)
        if main_loop is not None:
            main_loop["product"] = product
            tree = [main_loop] + kids
        # Span/start over the whole tree, so the main loop (which starts first)
        # anchors the session start.
        s, e, dur = _span(tree)
        rs = parse_iso(s)
        if rs is None or not (start <= rs < end):
            continue
        agg = _aggregate(tree)
        sessions.append({
            "session_id": uuid,
            "kind": "interactive",
            "root_run_id": None,
            "origin": "interactive",
            "product": product,
            "agent": "co-session",
            "label": f"interactive · {product}",
            "task": "Interactive co session (main loop + captured subagents)"
                    if main_loop else
                    "Interactive co session (captured subagents only; transcript not found)",
            "model": main_loop["model"] if main_loop else next((k["model"] for k in kids), "?"),
            "started_at": s,
            "ended_at": e,
            "duration_s": dur,
            "worker_count": len(kids),
            "status": "interactive",
            "main_loop_captured": main_loop is not None,
            **agg,
            "nodes": sorted(tree, key=lambda x: (x.get("depth", 0), x.get("started_at") or "")),
        })

    # Deterministic-launcher waves: one synthetic session per wave key. The
    # launcher (ARCH-268 overnight, ARCH-122 weekly curation) is a bash sequencer
    # with no run of its own, so unlike an agentctl orchestrator there is no real
    # root run to collect under; we synthesize a row grouping the top-level runs it
    # spawned, each carrying the shared wave key, with each run's --parent'd workers
    # nested beneath it. The wave key is either the overnight `<product>/<day>` form
    # (no colon) or an explicit `<kind>:<scope>` form (e.g. `curation:2026-06-28`)
    # that names its own kind/label.
    for wave, stage_ids in waves.items():
        tree: list[dict] = []
        for sid in stage_ids:
            tree.extend(collect(sid))  # stage root at depth 0, its workers nested
        if not tree:
            continue
        s, e, dur = _span(tree)
        rs = parse_iso(s)
        if rs is None or not (start <= rs < end):
            continue
        agg = _aggregate(tree)
        wave_kind, sep, scope = wave.partition(":")
        if sep:  # explicit `<kind>:<scope>` wave (curation, etc.)
            kind = wave_kind
            product = "all"  # one run spans every product it swept
            label = f"{wave_kind} · {scope}"
            task = f"Weekly {wave_kind} run ({scope})"
            agent = f"{wave_kind}-run"
            session_id = wave  # already `<kind>:<scope>`, don't double the kind
        else:  # overnight `<product>/<day>` (back-compat)
            kind = "overnight"
            product, _, day = wave.partition("/")
            product = product or "?"
            label = f"overnight · {product} · {day}" if day else f"overnight · {product}"
            task = f"Overnight phase-split night ({wave})"
            agent = "overnight-night"
            session_id = f"overnight:{wave}"
        sessions.append({
            "session_id": session_id,
            "kind": kind,
            "root_run_id": None,
            "origin": "scheduled",
            "product": product,
            "agent": agent,
            "label": label,
            "task": task,
            "model": next((node.get("model") for node in tree if node.get("model") and node.get("model") != "?"), "?"),
            "started_at": s,
            "ended_at": e,
            "duration_s": dur,
            # workers = every node beyond the top-level run roots themselves.
            "worker_count": max(0, len(tree) - len(stage_ids)),
            "status": "scheduled",
            "main_loop_captured": False,
            **agg,
            "nodes": sorted(tree, key=lambda x: (x["depth"], x.get("started_at") or "")),
        })

    # Interactive co sessions whose cost lives ONLY in the transcript — a session that
    # dispatched no captured children never enters `interactive` above. The dominant co
    # cost is the main loop (ARCH-280), so dropping these under-reports spend badly
    # (operator 2026-06-30: four of five all-day sessions and ~$600 missing). Scan every
    # product-root transcript dir — excluding worktree dirs (dispatched workers,
    # #3b) and agent-runs sidecars — bounded to transcripts *touched within the window*
    # so the 15-min producer never re-parses the whole multi-GB corpus. A uuid already
    # surfaced (it had children) is skipped before the read, so only genuinely
    # main-loop-only sessions pay the parse cost. Product comes from the transcript's
    # own cwd (co_main_loop_node → _resolve_product), replacing the old PA-only allowlist.
    surfaced_uuids = {s["session_id"] for s in sessions if s.get("kind") == "interactive"}
    surfaced_uuids |= set(interactive.keys())
    # Lower-bound only: a file last written before the window can't hold an in-window
    # session, so skip it (the perf win — old transcripts aren't re-parsed). Don't
    # upper-bound: a long session that started in-window may be touched after it, and
    # the authoritative `start <= rs < end` check on the reconstructed start still
    # selects correctly. Pad a day for cross-midnight-local skew.
    lo_ts = (start - timedelta(days=1)).timestamp()
    for tdir in CLAUDE_PROJECTS.iterdir():
        name = tdir.name.lower()
        if _CONVIVY_DIR_MARKER not in name or "worktrees" in name or "agent-runs" in name:
            continue
        if not tdir.is_dir():
            continue
        for tpath in tdir.glob("*.jsonl"):
            uuid = tpath.stem
            if uuid in surfaced_uuids:
                continue  # already surfaced (it had captured children)
            try:
                if tpath.stat().st_mtime < lo_ts:
                    continue  # untouched since before the window — don't parse it
            except OSError:
                continue
            main_loop = co_main_loop_node(uuid)
            if main_loop is None:
                continue
            product = main_loop["product"]
            main_loop = dict(main_loop, depth=0)
            s, e, dur = _span([main_loop])
            rs = parse_iso(s)
            if rs is None or not (start <= rs < end):
                continue
            surfaced_uuids.add(uuid)
            agg = _aggregate([main_loop])
            sessions.append({
                "session_id": uuid,
                "kind": "interactive",
                "root_run_id": None,
                "origin": "interactive",
                "product": product,
                "agent": "co-session",
                "label": f"interactive · {product}",
                "task": "Interactive co session (main loop only; no subagents dispatched)",
                "model": main_loop["model"],
                "started_at": s,
                "ended_at": e,
                "duration_s": dur,
                "worker_count": 0,
                "status": "interactive",
                "main_loop_captured": True,
                **agg,
                "nodes": [main_loop],
            })

    sessions.sort(key=lambda x: x.get("started_at") or "", reverse=True)
    return sessions


def _short_task(task: str, n: int = 80) -> str:
    """A compact label from a long free-text task (first line, clipped)."""
    if not task:
        return ""
    first = task.strip().splitlines()[0]
    return first if len(first) <= n else first[: n - 1] + "…"


def sessions_for_days(days: int) -> list[dict]:
    """Convenience: sessions whose root started within the last `days` (local)."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    return build_sessions(start, end)


def build_outcomes(start: datetime, end: datetime) -> list[dict]:
    """Cost-per-outcome rollup (View A): one row per PR, cost summed across the
    dispatch chain that produced it.

    An outcome is a run-dir that opened a PR (has pr-link.json). Its cost is the
    subtree cost rooted at that node — the producing agent (coder/refactorer/
    bug-fixer) plus anything it spawned. Known limitation: reviewers/security-
    reviewers are usually dispatched as the orchestrator's *siblings* of the
    producing node, not its children, so their cost is attributed to the session,
    not folded into the PR here; review cost lands in the session total (View B),
    not the per-PR chain. Merge status isn't joined (the run-dir records opened,
    not merged) — that's a scorecard cross-ref left for later."""
    nodes = index_nodes(start, end)

    run_children: dict[str, list[str]] = {}
    for run_id, n in nodes.items():
        if n["kind"] == "sub":
            continue  # sub-* link by UUID and don't open PRs
        p = n["parent_run"]
        if p and p in nodes:
            run_children.setdefault(p, []).append(run_id)

    def subtree_usd(rid: str) -> tuple[float | None, list[str], bool]:
        total, stack, seen, unpriced, missing = 0.0, [rid], set(), set(), False
        while stack:
            x = stack.pop()
            if x in seen or x not in nodes:
                continue
            seen.add(x)
            total += node_usd_floor(nodes[x])
            unpriced.update(nodes[x].get("unpriced_models") or [])
            missing = missing or nodes[x]["cost_missing"]
            stack.extend(run_children.get(x, []))
        total = round(total, 6)
        unmeasured = bool(unpriced) or missing
        return ((None if unmeasured and total == 0.0 else total),
                sorted(unpriced), missing)

    def root_of(rid: str) -> str:
        cur = nodes[rid]
        while cur.get("parent_run") and cur["parent_run"] in nodes:
            rid = cur["parent_run"]
            cur = nodes[rid]
        return rid

    outcomes: list[dict] = []
    for rid, n in nodes.items():
        if not n.get("pr_url"):
            continue
        st = parse_iso(n["started_at"])
        if st is None or not (start <= st < end):
            continue
        root_id = root_of(rid)
        root = nodes.get(root_id, n)
        chain_usd, chain_unpriced, chain_missing = subtree_usd(rid)
        outcomes.append({
            "pr_url": n["pr_url"],
            "pr_number": n["pr_number"],
            "product": n["product"],
            "agent": n["agent"],
            "model": n["model"],
            "date": n["started_at"],
            "node_usd": n["usd"],
            "chain_usd": chain_usd,
            "unpriced_models": chain_unpriced,
            # A chain with a cost-missing run is a floor: its total is the priced
            # dollars, and this says some run in it has no cost record.
            "chain_cost_missing": chain_missing,
            "node_run_id": rid,
            "session_root": root_id,
            "session_origin": root["origin"],
        })
    outcomes.sort(key=lambda x: x["chain_usd"] or 0.0, reverse=True)
    return outcomes


def outcomes_for_days(days: int) -> list[dict]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    return build_outcomes(start, end)


# --- cost by work item (E16·4) ----------------------------------------------
#
# Joins each run's cost to the work item it served, from run directories only. The
# Library's per-run record is the authoritative one (platform/decisions/0020); these
# totals are the Bosun's half and say so wherever they are shown.
#
# Attribution, in order:
#   • a run whose started_at does not parse is unattributed (no-start);
#   • a supervisor (registry.is_supervisor) served several items, so it stays
#     unattributed with its own total and its cost is never split;
#   • a sub-* directory is a Task subagent (subagent). The SubagentStop hook stamps its
#     parent_run with the Claude session UUID (tools/subagent-telemetry-emit.py). The
#     same UUID is meta.co_session on each parentless run that session dispatched
#     (bin/agentctl _co_session), and one session can dispatch runs against several
#     items, so a match names a session, not an item. No sub-* is joined to an item;
#   • meta.issue, when the item it names is in the list;
#   • else the run's PR, when exactly one item's linked PR is that PR;
#   • else unattributed.
# A run whose PR links to a different item than its meta.issue is counted as a
# disagreement, and meta.issue wins.
#
# Attribution is read-time: it is computed each time the report runs, from the items'
# current PR links. Relinking an item's PR therefore moves every earlier run on that
# PR that lacks meta.issue to the new item.


def _in_window(node: dict, start: datetime, end: datetime) -> bool:
    """Whether a run started in [start, end). A run whose started_at does not parse
    has no time to test, so its directory date decides instead (the directory is named
    for the start date, see the module docstring). Such a run is then filed under
    no-start by build_item_costs, so it is still counted in the report."""
    started = parse_iso(node["started_at"])
    if started is None:
        return start.date().isoformat() <= node["date"] <= end.date().isoformat()
    return start <= started < end


def _norm_url(url: str) -> str:
    return str(url).strip().rstrip("/").lower()


# A PR link the join indexes: a convivy pull page, and nothing else.
_CONVIVY_PR_URL = re.compile(r"https://github\.com/convivy/[^/]+/pull/\d+")


def _index_prs(items: list[dict]) -> tuple[dict[str, set[str]], dict[tuple[str, str], set[str]]]:
    """Item ids by linked PR: by pr_url, and by (repo name, PR number) from pr_repo
    ("owner/name") and pr. A PR number is only meaningful with its repo.

    Only convivy's PRs are indexed. The Library stores a filer's refs as given, so a link
    to another owner's repo, or to a URL that is not a convivy pull page, joins no run.
    build_item_costs states the trust that remains."""
    by_url: dict[str, set[str]] = {}
    by_number: dict[tuple[str, str], set[str]] = {}
    for it in items:
        url = _norm_url(it["pr_url"]) if it.get("pr_url") else ""
        if _CONVIVY_PR_URL.fullmatch(url):
            by_url.setdefault(url, set()).add(it["id"])
        owner, sep, name = str(it.get("pr_repo") or "").partition("/")
        if sep and owner.lower() == "convivy" and name and it.get("pr") is not None:
            by_number.setdefault((name, str(it["pr"])), set()).add(it["id"])
    return by_url, by_number


def _linked_items(node: dict, by_url: dict, by_number: dict) -> set[str]:
    """Item ids whose linked PR is this run's PR. The run's PR number is matched with
    its own meta.repo, never with the item's product: product is a display bucket
    and does not name a repo."""
    found: set[str] = set()
    if node.get("pr_url"):
        found |= by_url.get(_norm_url(node["pr_url"]), set())
    number = node["pr_number"] if node.get("pr_number") is not None else node.get("pr")
    if number is not None and node.get("repo"):
        found |= by_number.get((node["repo"], str(number)), set())
    return found


def item_for_pr(pr_url: str | None, pr_number, repo: str | None, items: list[dict]) -> str | None:
    """The single work item a run's PR resolves to, by `build_item_costs`' own
    PR-match rule (`_linked_items`, over an index built here from `items`):
    exactly one item links this PR, by URL or by (repo, number). None when no
    item links it, or more than one does (the same "no-link"/"pr-ambiguous"
    outcomes `build_item_costs` reports for a run's node) — never raises.

    The one function the run-cost side (`build_item_costs`, through
    `_linked_items`) and the ledger side (the Library posters in
    `bin/agentctl` and `bin/model-scorecard`, through `ledger.resolve_item_id`)
    both resolve a bare PR to an item through, so a run's meta.issue-less
    attribution can't drift between the two (E16)."""
    by_url, by_number = _index_prs(items)
    linked = _linked_items(
        {"pr_url": pr_url, "pr_number": pr_number, "pr": None, "repo": repo},
        by_url, by_number)
    return next(iter(linked)) if len(linked) == 1 else None


def _plus(total: float | None, usd: float | None) -> float | None:
    """Add one run's dollars. The total is None once any run's usd is None (an unpriced
    model or no cost record), so an unmeasured run is never summed as $0."""
    if total is None or usd is None:
        return None
    return round(total + usd, 6)


def _lanes(nodes: list[dict]) -> dict[str, dict]:
    """Totals per billing lane (`billing_source`, raw). Lanes are never summed into
    one figure: each carries its own agent and model split, and the count of runs
    whose cost record is missing (`cost_missing_runs`)."""
    lanes: dict[str, dict] = {}
    for n in nodes:
        lane = lanes.setdefault(n["billing_source"], {
            "runs": 0, "usd": 0.0, "unpriced_models": set(), "cost_missing_runs": 0,
            "by_agent": {}, "by_model": {}})
        lane["runs"] += 1
        lane["usd"] = _plus(lane["usd"], n["usd"])
        lane["cost_missing_runs"] += int(n["cost_missing"])
        lane["unpriced_models"].update(n["unpriced_models"])
        lane["by_agent"][n["agent"]] = _plus(lane["by_agent"].get(n["agent"], 0.0), n["usd"])
        for m, usd in n["models"].items():
            lane["by_model"][m] = _plus(lane["by_model"].get(m, 0.0), usd)
    return {
        bs: {**lane,
             "unpriced_models": sorted(lane["unpriced_models"]),
             "by_agent": dict(sorted(lane["by_agent"].items())),
             "by_model": dict(sorted(lane["by_model"].items()))}
        for bs, lane in sorted(lanes.items())
    }


def build_item_costs(start: datetime, end: datetime, items: list[dict], *,
                     node_filter: Callable[[dict], bool] | None = None) -> dict:
    """Run cost by the work item each run served, for runs that started in [start, end).

    `items` is the Library's work-item list in any state. It is an argument, so this
    makes no network call. `node_filter`, passed straight to `index_nodes`, is checked
    before a run enters `runs` below — a run it refuses never joins an item, counts
    toward `run_count`, or appears in `unattributed`. Returns:
      items           one row per input item, in input order: run_count, run_ids,
                      attribution (runs per how they joined), by_billing_source
      unattributed    count, run_ids, by_reason and by_billing_source for every run
                      that joined no item, so each run sits in a row or here. Reasons:
                      no-start (unparseable started_at), multi-item (a supervisor),
                      subagent (a sub-* Task subagent), issue-not-listed, pr-ambiguous,
                      no-link
      disagreements   runs whose meta.issue names a different item from the one
                      their PR links to; meta.issue wins
      run_count       runs read in the window
    A None total means some run in that lane has no cost record or an unpriced model;
    cost_missing_runs counts the first kind, and the names of the second are in
    unpriced_models beside it. Attribution is read-time (see the section note above).

    Trust. A PR link is an item field the Library stores as the filer supplied it, so
    anyone who can file an item can link a convivy PR. The runs on that PR that carry no
    meta.issue then join the filer's item. The effect stops at this report's attribution.
    When two items link the same PR, its runs are unattributed (pr-ambiguous), so a forged
    link to a PR that a real item already links is visible there. A forged link can also
    raise `disagreements` for a run that carries meta.issue, without moving that run. The
    join adds no further guard against this."""
    by_url, by_number = _index_prs(items)
    item_ids = {it["id"] for it in items}
    joined: dict[str, list[dict]] = {it["id"]: [] for it in items}
    how: dict[str, Counter] = {it["id"]: Counter() for it in items}
    loose: list[tuple[dict, str]] = []
    disagreements = 0

    runs = [n for n in index_nodes(start, end, node_filter=node_filter).values()
           if _in_window(n, start, end)]
    for node in runs:
        if parse_iso(node["started_at"]) is None:
            loose.append((node, "no-start"))
            continue
        if R.is_supervisor(node["agent"]):
            loose.append((node, "multi-item"))
            continue
        if node["kind"] == "sub":
            loose.append((node, "subagent"))
            continue
        issue = node.get("issue")
        linked = _linked_items(node, by_url, by_number)
        pr_item = next(iter(linked)) if len(linked) == 1 else None
        if issue and pr_item and pr_item != issue:
            disagreements += 1
        if issue in item_ids:
            joined[issue].append(node)
            how[issue]["meta.issue"] += 1
        elif issue:
            loose.append((node, "issue-not-listed"))
        elif pr_item:
            joined[pr_item].append(node)
            how[pr_item]["pr"] += 1
        elif linked:
            loose.append((node, "pr-ambiguous"))
        else:
            loose.append((node, "no-link"))

    rows = [{
        "id": it["id"],
        "product": it.get("product"),
        "state": it.get("state"),
        "title": it.get("title"),
        "run_count": len(joined[it["id"]]),
        "run_ids": sorted(n["run_id"] for n in joined[it["id"]]),
        "attribution": {"meta.issue": how[it["id"]]["meta.issue"],
                        "pr": how[it["id"]]["pr"]},
        "by_billing_source": _lanes(joined[it["id"]]),
    } for it in items]
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "run_count": len(runs),
        "items": rows,
        "unattributed": {
            "count": len(loose),
            "run_ids": sorted(n["run_id"] for n, _ in loose),
            "by_reason": dict(sorted(Counter(reason for _, reason in loose).items())),
            "by_billing_source": _lanes([n for n, _ in loose]),
        },
        "disagreements": disagreements,
    }


# --- cost by epic and by Course (E16·2) --------------------------------------
#
# Joins build_item_costs' per-item rows up one more level: to the epic each
# item's spend counts against, and the Course that orders those epics. The
# ledger can't supply these figures yet (no writer, no lane column, uncapped
# projects aren't recorded — platform/decisions/0020's successor), so this is
# built from run records and says "cannot be measured" wherever that leaves a
# gap, rather than showing a partial total.
#
# The grouping is the Library's own rule for a ledger entry's epic_id
# (store.py 3511-3515), reproduced here so a run-record figure files under the
# same key the ledger will one day be checked against: an epic counts as
# itself, a child counts under its immediate parent (one hop, never walked
# further), and a non-epic whose parent is null OR names its product's
# corrections queue goes under CORRECTIONS (one-home-per-work-item,
# library/specs/one-home-per-work-item). A queue is identified by looking its
# id up against the Library's corrections-queues list, never by a `cq_`
# prefix on the string — the plan rules the prefix out as a reader.

CORRECTIONS = "corrections"  # mirrors the Library's LEDGER_EPIC_CORRECTIONS (store.py:3117)

# Mirrors issue_client.RESOLVED_STATES / the Library's ITEM_RESOLUTIONS
# (store.py:1044). Kept local rather than imported: cost_join reads only run
# directories and never talks to the Library, and this is a closed set the
# Library itself pins in a client/server agreement test.
_FINISHED_STATES = frozenset({"fixed", "wontfix", "duplicate", "redirected"})


def _epic_for_item(item: dict, queue_ids: set[str]) -> str:
    """The epic id an item's spend rolls up to, by the Library's own rule: an
    epic counts as itself; a non-epic with a parent counts under that parent,
    whether or not the parent itself resolves to a real row (the Library's rule
    is syntactic on the item's own fields, not a walk of the parent chain),
    UNLESS the parent's id is in `queue_ids`, in which case it counts under
    CORRECTIONS like a null parent does. `queue_ids` must be the Library's own
    corrections-queue ids (`issue_client.list_corrections_queues`) — never
    inferred from the string's shape, which the plan this mirrors rules out as
    a way to tell a queue from an epic."""
    if item.get("type") == "epic":
        return item["id"]
    parent_id = item.get("parent_id")
    if not parent_id or parent_id in queue_ids:
        return CORRECTIONS
    return parent_id


def _merge_lane_dicts(lane_dicts: list[dict[str, dict]]) -> dict[str, dict]:
    """Combine several `_lanes()`-shaped dicts into one, the same way `_lanes`
    itself combines nodes into a lane: a billing_source's `runs` adds, `usd`
    adds through `_plus` (None once any input is None), `by_agent`/`by_model`
    add per key the same way, and `unpriced_models`/`cost_missing_runs` union
    and sum. One billing_source never mixes with another — the no-cross-lane-
    summing guarantee `_lanes` keeps, extended one altitude up (several items'
    lanes rolled into one epic's, or several epics' into a Course's)."""
    merged: dict[str, dict] = {}
    for lanes in lane_dicts:
        for bs, lane in lanes.items():
            acc = merged.setdefault(bs, {
                "runs": 0, "usd": 0.0, "unpriced_models": set(),
                "cost_missing_runs": 0, "by_agent": {}, "by_model": {}})
            acc["runs"] += lane["runs"]
            acc["usd"] = _plus(acc["usd"], lane["usd"])
            acc["cost_missing_runs"] += lane["cost_missing_runs"]
            acc["unpriced_models"].update(lane["unpriced_models"])
            for agent, usd in lane["by_agent"].items():
                acc["by_agent"][agent] = _plus(acc["by_agent"].get(agent, 0.0), usd)
            for model, usd in lane["by_model"].items():
                acc["by_model"][model] = _plus(acc["by_model"].get(model, 0.0), usd)
    return {
        bs: {**lane, "unpriced_models": sorted(lane["unpriced_models"]),
             "by_agent": dict(sorted(lane["by_agent"].items())),
             "by_model": dict(sorted(lane["by_model"].items()))}
        for bs, lane in sorted(merged.items())
    }


def build_course_costs(start: datetime, end: datetime, items: list[dict],
                       course: dict, epic_progress: dict[str, dict | None],
                       queue_ids: set[str] | None) -> dict:
    """Run cost grouped by epic and rolled up to one Course, from
    build_item_costs' per-item rows.

    `course` is the Course dict `issue_client.get_course` returns: its
    `entries` is the ordered list of epic ids this function reports on. An
    epic with attributed cost that is not one of this Course's entries is
    outside what THIS Course can report, and does not appear here — report it
    against whichever Course actually orders it. `epic_progress` maps each
    entry id to the `progress` dict `issue_client.get_item` returned for it
    (or None where that read was skipped or carried none).

    `queue_ids` is the Library's corrections-queue ids
    (`issue_client.list_corrections_queues`), used by `_epic_for_item` to tell
    a queue parent from an epic parent. Pass `set()` when the Library reports
    none exist (a 404 from that route — the deploy that adds it has not
    landed, so no item can carry a queue parent either). Pass `None` when the
    lookup itself failed for any other reason: a parent id this function
    cannot resolve might be a queue or might be an epic outside this Course's
    entries, and telling those apart wrongly would misfile queue-parented
    spend as an epic's (or drop it silently) instead of reporting the gap, so
    `corrections` reports `cannot_be_measured` instead of a count that might
    be wrong. Epics and totals are unaffected, since every entry id is
    already known from `course` regardless of `queue_ids`.

    Returns:
      window        the run-cost window, as build_item_costs reports it
      epics         one row per Course entry, IN COURSE ORDER: id, title,
                    state, position (one of "reached"/"in_flight"/
                    "remaining"/"missing", from the Course's own `position`),
                    progress (from epic_progress), run_count, and lanes
                    (billing_source -> totals/by_model/by_agent/runs — never
                    summed across lanes, and never collapsed into one
                    aggregate key on the row)
      corrections   the same `lanes` shape, for items that grouped under
                    CORRECTIONS, plus the item ids that contributed, and its
                    own cannot_be_measured/reason pair (set when `queue_ids`
                    was None; distinct from the top-level pair, which is
                    about the Course's epics, not this bucket)
      totals        this Course's own epics' lanes, merged across epics but
                    never across lanes: billing_source -> totals/by_model
      unattributed  build_item_costs' own block, unchanged
      cannot_be_measured   True when none of the Course's own epics have any
                    run attributed to them in this window — distinct from a
                    lane that totals exactly $0 for runs that were measured
      reason        set beside cannot_be_measured when it is True, else None
    """
    item_costs = build_item_costs(start, end, items)
    rows_by_id = {row["id"]: row for row in item_costs["items"]}
    resolved_queue_ids = queue_ids if queue_ids is not None else set()

    group_lanes: dict[str, list[dict]] = {}
    group_item_ids: dict[str, list[str]] = {}
    group_runs: dict[str, int] = {}
    for it in items:
        row = rows_by_id.get(it["id"])
        if not row or not row["run_count"]:
            continue
        epic_id = _epic_for_item(it, resolved_queue_ids)
        group_lanes.setdefault(epic_id, []).append(row["by_billing_source"])
        group_item_ids.setdefault(epic_id, []).append(it["id"])
        group_runs[epic_id] = group_runs.get(epic_id, 0) + row["run_count"]

    entries = course.get("entries") or []
    position = course.get("position") or {}
    reached = set(position.get("reached_ids") or [])
    in_flight = set(position.get("in_flight_ids") or [])
    remaining = set(position.get("remaining_ids") or [])
    resolved = {it["id"]: it for it in (course.get("items") or []) if "missing" not in it}

    def _position_of(eid: str) -> str:
        if eid in reached:
            return "reached"
        if eid in in_flight:
            return "in_flight"
        if eid in remaining:
            return "remaining"
        return "missing"

    epics = []
    for eid in entries:
        row = resolved.get(eid) or {}
        epics.append({
            "id": eid,
            "title": row.get("title"),
            "state": row.get("state"),
            "position": _position_of(eid),
            "progress": epic_progress.get(eid),
            "run_count": group_runs.get(eid, 0),
            "lanes": _merge_lane_dicts(group_lanes.get(eid, [])),
        })

    if queue_ids is None:
        corrections = {
            "item_ids": [], "run_count": 0, "lanes": {},
            "cannot_be_measured": True,
            "reason": "the corrections-queue lookup failed, so a parent that "
                      "names a queue cannot be told apart from one that names "
                      "an epic outside this Course",
        }
    else:
        corrections = {
            "item_ids": sorted(group_item_ids.get(CORRECTIONS, [])),
            "run_count": group_runs.get(CORRECTIONS, 0),
            "lanes": _merge_lane_dicts(group_lanes.get(CORRECTIONS, [])),
            "cannot_be_measured": False,
            "reason": None,
        }

    cannot_be_measured = not any(e["run_count"] for e in epics)
    reason = None
    if cannot_be_measured:
        reason = ("this Course has no entries" if not entries else
                  "none of this Course's epics have any run attributed to "
                  "them in this window")

    return {
        "window": item_costs["window"],
        "epics": epics,
        "corrections": corrections,
        "totals": _merge_lane_dicts([e["lanes"] for e in epics]),
        "unattributed": item_costs["unattributed"],
        "cannot_be_measured": cannot_be_measured,
        "reason": reason,
    }


# --- ledger reconciliation (E16·5) -------------------------------------------
#
# The ledger's own total for an epic is read from `GET /ledger-entries`
# (`issue_client.list_ledger_entries`), not reimplemented here — this module
# never talks to the Library (see its module docstring), so the fetch itself
# is the caller's job (`bin/work-item-cost`); what belongs here is comparing
# what came back against the run records cost_join already built.
#
# model-scorecard's `cost_usd` and this module's per-run `usd` are NOT always
# the same figure, by construction: `_usd_fields` nulls `usd` whenever a run
# carries an unpriced model or a missing cost record (`cost_missing`), so a
# ledger entry posted from a run's raw `cost.json` figure would read as a
# false mismatch against a run-record `usd` of `None`. Both model-scorecard's
# `cost_usd` and this module's `priced_usd` come from the exact same source,
# though: `cost.json`'s own `usd` field, rounded to 6 decimals in both places
# (`load_node`'s `cost.get("usd")`, `build_row`'s `cost.get("usd", 0.0)`). A
# reconciliation compares the ledger's `usd` against `priced_usd`, never
# against `usd`, for exactly this reason.
#
# A ledger entry's `lane` (`gateway`/`subscription`/`openai-subscription`/null)
# and a run record's `billing_source` (`subscription_credit`,
# `provider_api:openai`, ...) are two
# different vocabularies describing the same underlying split, not one
# shared key space — `post_ledger_entry` sends its own `lane` (E1·6), computed
# by `model-scorecard` from the run's model string rather than read from
# `billing_source`, so the two remain free to disagree in theory even though
# they describe the same split. Per-run amount comparison does not need them
# to agree; the per-lane totals below are reported side by side, one dict per
# vocabulary, never merged into one.


def build_epic_run_costs(start: datetime, end: datetime, items: list[dict],
                         queue_ids: set[str] | None) -> dict[str, dict[str, dict]]:
    """Run-level cost by epic: the same one-hop grouping `build_course_costs`
    applies to `build_item_costs`' per-item lanes, kept at run-id granularity
    instead of pre-summed into a lane. A ledger reconciliation compares one
    run against one ledger entry, so it needs each run's own figure, not a
    lane total that has already erased which run contributed what.

    `queue_ids` is passed straight to `_epic_for_item`, same meaning as in
    `build_course_costs`: the Library's corrections-queue ids, or `None` when
    that lookup failed. Passing `None` here never miscounts an epic's own
    run costs — a queue id, real or not, never collides with a real epic id
    among a Course's entries — it only affects whether a queue-parented run
    is grouped under its true queue or (wrongly, when `queue_ids` is `None`)
    under its literal parent id, neither of which this function's callers
    read.

    Returns `{epic_id: {run_id: {"priced_usd": float, "billing_source": str}}}`.
    """
    item_costs = build_item_costs(start, end, items)
    nodes = index_nodes(start, end)
    by_item = {it["id"]: it for it in items}
    resolved_queue_ids = queue_ids if queue_ids is not None else set()
    out: dict[str, dict[str, dict]] = {}
    for row in item_costs["items"]:
        it = by_item.get(row["id"])
        if it is None:
            continue
        epic_id = _epic_for_item(it, resolved_queue_ids)
        bucket = out.setdefault(epic_id, {})
        for rid in row["run_ids"]:
            node = nodes.get(rid)
            if node is None:
                continue
            bucket[rid] = {"priced_usd": node["priced_usd"],
                          "billing_source": node["billing_source"]}
    return out


def reconcile_epic_cost(run_costs: dict[str, dict], ledger_entries: list[dict],
                        run_epic_map: dict[str, str], epic_id: str) -> dict:
    """Compare one epic's run-record figures (`run_costs`, i.e.
    `build_epic_run_costs(...)[epic_id]`, or `{}` for an epic with none) against
    the Library's own ledger rows for that epic (`ledger_entries`, every page of
    `issue_client.list_ledger_entries(epic_id=epic_id)`).

    `run_epic_map` is the GLOBAL run_id -> epic_id this Course's run records
    attribute each run to — every epic's bucket from `build_epic_run_costs`
    merged into one dict — used to tell "the ledger has no entry for this run"
    apart from "the ledger filed this run under a DIFFERENT one of this
    Course's epics than cost_join did."

    The `"epic"` mismatch this produces compares two readings of the SAME
    field: the Library's filed `item_id` (what `model-scorecard` sent it,
    itself `meta.json`'s `"issue"` in the run's own directory) against
    `run_epic_map`'s attribution (`load_node`'s own read of that same
    `"issue"` field). It catches the two sides mapping one recorded item to
    two different epics. It does NOT catch a `meta.json` `"issue"` rewritten
    after dispatch by any process running as the operator's user outside the
    run's own sandbox (a sandboxed dispatch's own Bash is denied that write
    under the runs root) — both sides would then read the
    rewritten value and agree. `telemetry.py`'s trust-boundary note on
    `cost.json` (a run's own directory is writable by that same outside
    writer) accepts the same posture here, for the same reason: no such
    forgery of this field has been observed.

    Voided entries (`voided_at` set) are dropped before anything else. A run
    outside cost_join's `--days` window that the ledger still holds (ledger
    history is not time-windowed) is reported under `ledger_only`, not as a
    mismatch — and a run-record run with no ledger entry at all (every run
    posted before this change, or to a product with no live ledger) is
    reported under `run_only`, equally not a mismatch: `ok` is driven only by
    `mismatches`.

    Returns:
      epic_id              echoed back, for a caller merging several of these
      run_total_by_lane     `priced_usd` summed by `billing_source`, over the
                           run_ids present on BOTH sides only
      ledger_total_by_lane  the ledger's `usd` summed by its own `lane`, over
                           the SAME run_ids — a different vocabulary (see the
                           module note above), never merged with the former
      both_run_ids          the run_ids the two totals above are computed over
      run_only              {count, usd, run_ids}: in the run records, absent
                           from this epic's ledger entries
      ledger_only           {count, usd, run_ids}: in this epic's ledger
                           entries, absent from the run records
      mismatches            a list of {run_id, kind: "amount", run_usd,
                           ledger_usd} for a run_id on both sides whose
                           figures disagree, and {run_id, kind: "epic",
                           cost_join_epic_id, ledger_epic_id} for a
                           `ledger_only` run_id `run_epic_map` attributes to
                           a DIFFERENT one of this Course's epics
      ok                    `not mismatches` — never set from `run_only`,
                           `ledger_only` or an unreachable Library; a caller
                           that could not even fetch `ledger_entries` reports
                           its own "unavailable" rather than calling this

    One run_id can carry SEVERAL ledger rows, not just one: `agentctl`'s live
    checkpoint posts under `dedup_key=f"{run_id}:live:{seq}"` (CQ·446) and its
    at-finish/backstop entry posts under a separate `dedup_key=run_id` —
    distinct rows the Library never merges. The ledger's own total for a run
    is every one of those rows added together; a mapping that kept only one
    row per run_id (whichever `list_ledger_entries` happened to return last —
    in practice the at-finish row, so only the small remainder left over
    after the live checkpoints already covered most of the run) would read as
    a mismatch against the run's full recorded cost even when the Library's
    own rows, summed, agree with it exactly."""
    live = [e for e in ledger_entries if not e.get("voided_at")]
    ledger_by_run: dict[str, list[dict]] = {}
    for e in live:
        rid = e.get("run_id")
        if rid:
            ledger_by_run.setdefault(rid, []).append(e)

    def _ledger_usd(rid: str) -> float:
        return round(sum(float(e.get("usd") or 0.0) for e in ledger_by_run[rid]), 6)

    run_ids = set(run_costs)
    ledger_ids = set(ledger_by_run)
    both = sorted(run_ids & ledger_ids)
    run_only_ids = sorted(run_ids - ledger_ids)
    ledger_only_ids = sorted(ledger_ids - run_ids)

    run_total_by_lane: dict[str, float] = {}
    for rid in both:
        lane = run_costs[rid]["billing_source"] or "unknown"
        run_total_by_lane[lane] = round(
            (run_total_by_lane.get(lane) or 0.0) + run_costs[rid]["priced_usd"], 6)

    ledger_total_by_lane: dict[str, float] = {}
    for rid in both:
        for e in ledger_by_run[rid]:
            lane = e.get("lane") or "unknown"
            ledger_total_by_lane[lane] = round(
                (ledger_total_by_lane.get(lane) or 0.0) + float(e.get("usd") or 0.0), 6)

    mismatches = []
    for rid in both:
        run_usd = round(float(run_costs[rid]["priced_usd"]), 6)
        ledger_usd = _ledger_usd(rid)
        if run_usd != ledger_usd:
            mismatches.append({"run_id": rid, "kind": "amount",
                               "run_usd": run_usd, "ledger_usd": ledger_usd})

    for rid in ledger_only_ids:
        actual_epic = run_epic_map.get(rid)
        if actual_epic and actual_epic != epic_id:
            mismatches.append({"run_id": rid, "kind": "epic",
                               "cost_join_epic_id": actual_epic, "ledger_epic_id": epic_id})

    run_only_usd = round(sum(run_costs[rid]["priced_usd"] for rid in run_only_ids), 6)
    ledger_only_usd = round(sum(_ledger_usd(rid) for rid in ledger_only_ids), 6)

    return {
        "epic_id": epic_id,
        "run_total_by_lane": run_total_by_lane,
        "ledger_total_by_lane": ledger_total_by_lane,
        "both_run_ids": both,
        "run_only": {"count": len(run_only_ids), "usd": run_only_usd, "run_ids": run_only_ids},
        "ledger_only": {"count": len(ledger_only_ids), "usd": ledger_only_usd,
                       "run_ids": ledger_only_ids},
        "mismatches": mismatches,
        "ok": not mismatches,
    }


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    values = sorted(values)
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return round((values[mid - 1] + values[mid]) / 2, 6)


# Reviewer-family agent names (`reviewer`, `security-reviewer`, or a
# `<product>-` prefixed variant like `sel-reviewer`) — moved here from
# `bin/model-scorecard` (which now imports this copy) so the skip-report's
# bucketing there and the review-run join `build_outcome_table` does below
# can't drift on what counts as a reviewer-shaped agent name. This also
# matches a shadow review (`RP.SHADOW_REVIEW_AGENTS`, e.g. `shadow-reviewer`):
# `model-scorecard` wants it bucketed as a reviewer-shaped cost, so the regex
# stays as-is; `_review_role` below carries its own, narrower exclusion for
# the outcome table instead of this shared regex picking up a role change.
REVIEWER_AGENT_RE = re.compile(r"(?:^|-)(?:security-)?reviewer$", re.IGNORECASE)

_SECURITY_REVIEWER_RE = re.compile(r"(?:^|-)security-reviewer$", re.IGNORECASE)

# A shadow review (CQ·526) is authenticated like a real reviewer stamp but never
# gates the merge (`RP.SHADOW_REVIEW_AGENTS`'s own docstring), so it must never
# stand in for the real reviewer or security-reviewer verdict a pass needs — a
# shadow APPROVE at the same sha as a REQUEST_CHANGES from the gating reviewer
# must not read as a pass. Built from `RP.SHADOW_REVIEW_AGENTS` (never a literal
# copy of the name) so the two can't drift, and from the same prefix shape
# `REVIEWER_AGENT_RE` uses, for a `<product>-shadow-reviewer` variant.
_SHADOW_REVIEWER_RE = re.compile(
    r"(?:^|-)(?:" + "|".join(re.escape(a) for a in RP.SHADOW_REVIEW_AGENTS) + r")$",
    re.IGNORECASE)


def _review_role(agent: str | None) -> str | None:
    """"reviewer" or "security-reviewer" for an agent name `REVIEWER_AGENT_RE`
    matches (an internal-app crew's own prefixed variant included), EXCLUDING
    a shadow review (`_SHADOW_REVIEWER_RE`); else None. `REVIEWER_AGENT_RE`
    only says a name is reviewer-shaped; a pass needs an APPROVE from each of
    the two gating roles at the same commit, so this tells them apart — and
    leaves a shadow review out of both roles, since its verdict is observed,
    never gating, and must never overwrite or stand in for one."""
    if not REVIEWER_AGENT_RE.search(agent or "") or _SHADOW_REVIEWER_RE.search(agent or ""):
        return None
    return "security-reviewer" if _SECURITY_REVIEWER_RE.search(agent or "") else "reviewer"


def _reviewer_runs_for_item(item_id: str, by_url: dict, by_number: dict,
                           nodes: dict[str, dict]) -> list[tuple[str, dict]]:
    """[(role, node), ...] for every reviewer-shaped node whose PR links to
    `item_id`, matched the same way `_linked_items` matches a run's PR to an
    item: via `pr_url`, or (repo, PR number)."""
    out = []
    for node in nodes.values():
        role = _review_role(node["agent"])
        if role is None:
            continue
        if item_id in _linked_items(node, by_url, by_number):
            out.append((role, node))
    return out


def _review_outcome(item_id: str, by_url: dict, by_number: dict,
                    nodes: dict[str, dict]) -> tuple[bool, bool, int | None]:
    """(reviewed, passed, rounds_to_pass) for one work item.

    `reviewed` is True iff some reviewer-shaped run is aimed at the item's own
    linked PR, regardless of whether it has posted a verdict yet — an item
    with no such run is left out of the pass-share denominator entirely
    rather than counted as a review that never passed.

    `passed`/`rounds_to_pass` aggregate that item's reviewer runs by
    `review_sha` first — a round is a distinct sha, numbered by the order its
    OWN earliest run started, never by which sha's double-APPROVE is found
    first while streaming (two shas can interleave: a later round's first run
    can start before an earlier round's last run does) — then return the
    first sha, in that first-start order, carrying an APPROVE `review_verdict`
    from both `reviewer` and `security-reviewer`; `rounds_to_pass` is that
    sha's round number. When `reviewer` or `security-reviewer` reviews the
    same sha more than once, the verdict from its own latest-started run at
    that sha wins. A run with no `review_sha` (not yet posted) or no
    `review_verdict` contributes to `reviewed` but decides no round."""
    runs = _reviewer_runs_for_item(item_id, by_url, by_number, nodes)
    if not runs:
        return False, False, None
    runs.sort(key=lambda rn: rn[1].get("started_at") or "")
    sha_order: list[str] = []
    verdict_at_sha: dict[str, dict[str, str]] = {}
    for role, node in runs:
        sha = node.get("review_sha")
        if not sha:
            continue
        if sha not in verdict_at_sha:
            verdict_at_sha[sha] = {}
            sha_order.append(sha)
        verdict = node.get("review_verdict")
        if verdict:
            # `runs` is sorted by start above, so this overwrite is always the
            # latest-started run's verdict for this (role, sha) pair.
            verdict_at_sha[sha][role] = verdict
    for round_number, sha in enumerate(sha_order, start=1):
        seen = verdict_at_sha[sha]
        if seen.get("reviewer") == "APPROVE" and seen.get("security-reviewer") == "APPROVE":
            return True, True, round_number
    return True, False, None


# Resolved-but-abandoned states, apart from fixed: a FINISHED item (any
# `_FINISHED_STATES` member) that did not land as working code. Mirrors the
# Library's own split of its terminal states; fixed is the only one whose
# cost is a success to compare across models.
ABANDONED_STATES = frozenset(_FINISHED_STATES - {"fixed"})


def build_outcome_table(start: datetime, end: datetime, items: list[dict],
                        queue_ids: set[str] | None, *,
                        node_filter: Callable[[dict], bool] | None = None) -> dict:
    """Cost per outcome: agent x model x work-item class — the comparison
    E16's spec calls for: "a persona's cost is comparable across models on
    the same class of work," with class now the item's PLACE (planned work
    under an epic, or a correction from a corrections queue — `_epic_for_item`'s
    own rule) rather than the item's `type` field. `type` is not a classifier:
    the operator ruled on 2026-09-24 that work items are not typed, and
    `issue_create` now refuses bug/improvement/task, so `type` empties out as
    new items arrive.

    Reuses build_item_costs' own attribution (meta.issue first, then the run's
    PR), so a run lands in a row exactly where the per-item report placed it; a
    run that report left unattributed never enters a row, and neither does a
    run whose item this function's own classification excludes below — both
    are counted in `coverage` as unexplained, which is why coverage exists: a
    row-only view cannot say what share of spend it explains.

    `queue_ids` is passed straight to `_epic_for_item`, same meaning as
    `build_course_costs`: the Library's corrections-queue ids, or `None` when
    that lookup failed. When it is `None`, a non-epic item with a parent could
    name either a queue or an epic, and telling those apart wrongly would
    misclassify it, so such an item is left out of `rows` entirely (its runs
    count as unexplained in `coverage`, since `rows` cannot explain them
    either) rather than guessed into a class.

    `node_filter`, passed straight through to `build_item_costs` and to this
    function's own `index_nodes` call, is checked before a run enters either
    `rows` or `coverage` — the same "never filter an already-summed total"
    rule `index_nodes` itself states. It does NOT reach the reviewer-run join
    below: a reviewer run never carries the fields a caller's filter usually
    tests (a trial arm, an entity) — agentctl refuses `--trial` for a review
    agent, since reviewer and security-reviewer are the trial's own judges —
    so threading the producer-run filter through would zero every item's
    review stats under it. The join instead scopes itself the way every
    producer join here already does: by matching a reviewer run's own PR
    against `by_url`/`by_number`, which are built from this call's own
    (already filtered) `items`, never from `node_filter`.

    Grouped at (agent, model, class). Lanes are never summed within a group:
    each carries `runs`, `usd`, `unpriced_models`, `cost_missing_runs`,
    `fixed_items`, `median_fixed_item_usd`, `abandoned_items` and
    `abandoned_usd`. FIXED is state "fixed"; ABANDONED is wontfix, duplicate or
    redirected (`ABANDONED_STATES`) — apart from fixed, and the two are never
    summed together. Both are taken over THAT ITEM'S OWN total in this lane —
    summed across all of its runs, not only this group's — so they answer
    "what did an item like this end up costing", not "what did this group's
    slice of it cost"; an item with no priced cost in the lane is left out
    rather than counted as $0, the same floor every total in this module
    keeps. `abandoned_usd` is `0.0` when there are no abandoned items in the
    lane (a true, measured zero), and `None` when there are abandoned items
    but none of them priced in this lane (unmeasured, never a false $0).

    `coverage` says, per agent and per model, how many runs in the window
    landed in a row above and how many did not — the share of spend `rows`
    can explain. It keys on the same join `rows` itself is built from (an
    item's `meta.issue`, OR the run's own PR when meta carries none), not on
    the raw `meta.issue` field alone, so a run `rows` explains through a PR
    link is never also counted as unexplained. A run whose item this
    function's own class/queue ambiguity check (above) left out of `rows` is
    counted as unexplained too, for the same reason: `rows` cannot explain
    its spend either way. It counts every run build_item_costs itself
    counted (`run_count`), including one its own attribution left unjoined.

    `cannot_be_measured` is set with a `reason` when there is no attributable
    data — no run started in the window, every run that did start is
    unattributed, or (when `queue_ids` is `None`) every attributed run landed
    on an item the ambiguity check above left out of `rows` — distinct from a
    `rows` entry whose lane totals a measured $0.

    Returns {"window", "rows": [{"agent", "model", "class", "runs",
    "lanes": {billing_source: {...}}, "items", "reviewed_items",
    "passed_items", "review_pass_share", "median_rounds_to_pass",
    "median_duration_s"}], "coverage": {"by_agent": {...}, "by_model": {...}},
    "cannot_be_measured", "reason"}. A row exists only for a combination some
    run actually produced — there is no zero-filled cross product.

    `items` is the row's own work-item ids (every item some run in this
    (agent, model, class) bucket belongs to). `reviewed_items`/`passed_items`/
    `review_pass_share`/`median_rounds_to_pass` are computed over exactly
    that set, via `_review_outcome` (reviewer runs matched to each item's own
    linked PR the way `_linked_items` already matches a producer run, over
    EVERY reviewer run in the window regardless of `node_filter` — see the
    `node_filter` paragraph above) — `review_pass_share` is
    `passed_items / reviewed_items`, or None when `reviewed_items` is 0 (never
    a false $0-style zero for "nothing in this row was reviewed").
    `median_duration_s` is the median `duration_s` over this bucket's own runs
    (every lane), skipping a run with no recorded duration."""
    item_costs = build_item_costs(start, end, items, node_filter=node_filter)
    nodes = index_nodes(start, end, node_filter=node_filter)
    # Reviewer runs are never scoped by `node_filter` (see the docstring); when
    # a filter was given, the review join needs its own, unfiltered node index
    # rather than `nodes` above, which `node_filter` already thinned out.
    review_nodes = nodes if node_filter is None else index_nodes(start, end)
    item_lane_totals = {row["id"]: row["by_billing_source"] for row in item_costs["items"]}
    by_item_id = {it["id"]: it for it in items}
    resolved_queue_ids = queue_ids if queue_ids is not None else set()
    by_url, by_number = _index_prs(items)
    review_cache: dict[str, tuple[bool, bool, int | None]] = {}

    buckets: dict[tuple[str, str, str], dict] = {}
    covered_run_ids: set[str] = set()
    queue_ambiguous = False
    for row in item_costs["items"]:
        item = by_item_id.get(row["id"])
        if item is None or not row["run_count"]:
            continue
        if (queue_ids is None and item.get("type") != "epic"
                and item.get("parent_id")):
            queue_ambiguous = True
            continue  # queue vs. epic parent can't be told apart; leave it out
        item_class = _epic_for_item(item, resolved_queue_ids)
        if item_class != CORRECTIONS:
            item_class = "epic"
        state = item.get("state")
        for rid in row["run_ids"]:
            node = nodes.get(rid)
            if node is None:
                continue
            covered_run_ids.add(rid)
            bucket = buckets.setdefault(
                (node["agent"], node["model"], item_class),
                {"runs": 0, "lanes": {}, "fixed_item_ids": {}, "abandoned_item_ids": {},
                 "item_ids": set(), "durations": []})
            bucket["runs"] += 1
            bucket["item_ids"].add(row["id"])
            if node["duration_s"] is not None:
                bucket["durations"].append(node["duration_s"])
            lane = node["billing_source"]
            lb = bucket["lanes"].setdefault(lane, {
                "runs": 0, "usd": 0.0, "unpriced_models": set(), "cost_missing_runs": 0})
            lb["runs"] += 1
            lb["usd"] = _plus(lb["usd"], node["usd"])
            lb["cost_missing_runs"] += int(node["cost_missing"])
            lb["unpriced_models"].update(node["unpriced_models"])
            if state == "fixed":
                bucket["fixed_item_ids"].setdefault(lane, set()).add(row["id"])
            elif state in ABANDONED_STATES:
                bucket["abandoned_item_ids"].setdefault(lane, set()).add(row["id"])

    rows = []
    for (agent, model, item_class), bucket in sorted(buckets.items()):
        lanes = {}
        for lane, lb in sorted(bucket["lanes"].items()):
            fixed_ids = bucket["fixed_item_ids"].get(lane, set())
            fixed_totals = sorted(
                usd for iid in fixed_ids
                if (usd := item_lane_totals.get(iid, {}).get(lane, {}).get("usd")) is not None)
            abandoned_ids = bucket["abandoned_item_ids"].get(lane, set())
            abandoned_totals = [
                usd for iid in abandoned_ids
                if (usd := item_lane_totals.get(iid, {}).get(lane, {}).get("usd")) is not None]
            if not abandoned_ids:
                abandoned_usd = 0.0
            elif abandoned_totals:
                abandoned_usd = round(sum(abandoned_totals), 6)
            else:
                abandoned_usd = None
            lanes[lane] = {
                "runs": lb["runs"], "usd": lb["usd"],
                "unpriced_models": sorted(lb["unpriced_models"]),
                "cost_missing_runs": lb["cost_missing_runs"],
                "fixed_items": len(fixed_ids),
                "median_fixed_item_usd": _median(fixed_totals),
                "abandoned_items": len(abandoned_ids),
                "abandoned_usd": abandoned_usd,
            }
        item_ids = sorted(bucket["item_ids"])
        reviewed_items = 0
        passed_items = 0
        rounds_to_pass: list[float] = []
        for iid in item_ids:
            if iid not in review_cache:
                review_cache[iid] = _review_outcome(iid, by_url, by_number, review_nodes)
            reviewed, passed, rtp = review_cache[iid]
            if not reviewed:
                continue
            reviewed_items += 1
            if passed:
                passed_items += 1
                if rtp is not None:
                    rounds_to_pass.append(rtp)
        rows.append({
            "agent": agent, "model": model, "class": item_class,
            "runs": bucket["runs"], "lanes": lanes,
            "items": item_ids,
            "reviewed_items": reviewed_items,
            "passed_items": passed_items,
            "review_pass_share": (passed_items / reviewed_items) if reviewed_items else None,
            "median_rounds_to_pass": _median(rounds_to_pass),
            "median_duration_s": _median(bucket["durations"]),
        })

    coverage_by_agent: dict[str, dict] = {}
    coverage_by_model: dict[str, dict] = {}
    in_window_nodes = [n for n in nodes.values() if _in_window(n, start, end)]
    for n in in_window_nodes:
        in_a_row = n["run_id"] in covered_run_ids
        for cov, key in ((coverage_by_agent, n["agent"]), (coverage_by_model, n["model"])):
            c = cov.setdefault(key, {"runs_with_work_item": 0, "runs_without_work_item": 0})
            if in_a_row:
                c["runs_with_work_item"] += 1
            else:
                c["runs_without_work_item"] += 1

    cannot_be_measured = not rows
    reason = None
    if cannot_be_measured:
        if item_costs["run_count"] == 0:
            reason = "no run started in this window"
        elif queue_ids is None and queue_ambiguous:
            reason = ("the corrections-queue lookup failed, so a parent that "
                      "names a queue cannot be told apart from one that names "
                      "an epic")
        else:
            reason = "no run in this window was attributed to a work item"

    return {
        "window": item_costs["window"],
        "rows": rows,
        "coverage": {
            "by_agent": dict(sorted(coverage_by_agent.items())),
            "by_model": dict(sorted(coverage_by_model.items())),
        },
        "cannot_be_measured": cannot_be_measured,
        "reason": reason,
    }


def _label_prefix(label: str | None) -> str | None:
    """The part of a run's `label` field before its first ':', or None when the
    run carries no label at all. `label` is `agentctl spawn --label`'s value
    (meta.json), e.g. `changelog:convivy/widget#1050` groups as `changelog`."""
    return label.partition(":")[0] if label else None


def build_no_work_item_table(start: datetime, end: datetime, items: list[dict], *,
                             node_filter: Callable[[dict], bool] | None = None) -> dict:
    """Cost per outcome for runs that `build_item_costs`' own attribution rule
    (meta.issue first, then the run's PR) left unattributed — the gap
    `build_outcome_table` cannot see, since it only measures runs that rule
    joined to an item. `explainer` (the changelog-drain dispatch) and
    `web-researcher` carry no work item at all today, so every one of their
    runs lands here instead of in `build_outcome_table`'s rows.

    Reuses `build_item_costs`' own attribution rule and helpers rather than
    rebuilding them: a run enters this table exactly when it entered
    `build_item_costs`' own `unattributed`.

    Grouped at (agent, model, label prefix) (`_label_prefix`). Each row's
    `usd`/`unpriced_models`/`cost_missing_runs` are the same shape `_lanes`
    keeps (`usd` is None once any run's cost is missing or prices an unpriced
    model — never summed as $0), so the CLI's own `_money()` renders a row
    unchanged. `completed_runs` counts exit_status `completed` or
    `committed_not_pushed`; `errored_runs` counts `errored`.
    `median_completed_usd` is the median `usd` over completed runs that
    priced; a completed run with no cost figure counts in `runs` and in
    `completed_runs` but not here, the same floor `_median`'s callers already
    keep elsewhere in this module.

    Returns {"window", "rows": [{"agent", "model", "label", "runs", "usd",
    "unpriced_models", "cost_missing_runs", "completed_runs", "errored_runs",
    "median_completed_usd"}]}."""
    item_costs = build_item_costs(start, end, items, node_filter=node_filter)
    nodes = index_nodes(start, end, node_filter=node_filter)

    buckets: dict[tuple[str, str, str | None], dict] = {}
    for rid in item_costs["unattributed"]["run_ids"]:
        node = nodes.get(rid)
        if node is None:
            continue
        key = (node["agent"], node["model"], _label_prefix(node["label"]))
        b = buckets.setdefault(key, {
            "runs": 0, "usd": 0.0, "unpriced_models": set(), "cost_missing_runs": 0,
            "completed_runs": 0, "errored_runs": 0, "_completed_usd": []})
        b["runs"] += 1
        b["usd"] = _plus(b["usd"], node["usd"])
        b["unpriced_models"].update(node["unpriced_models"])
        b["cost_missing_runs"] += int(node["cost_missing"])
        if node["exit_status"] in ("completed", "committed_not_pushed"):
            b["completed_runs"] += 1
            if node["usd"] is not None:
                b["_completed_usd"].append(node["usd"])
        elif node["exit_status"] == "errored":
            b["errored_runs"] += 1

    rows = []
    for (agent, model, label), b in sorted(
            buckets.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or "")):
        rows.append({
            "agent": agent, "model": model, "label": label,
            "runs": b["runs"], "usd": b["usd"],
            "unpriced_models": sorted(b["unpriced_models"]),
            "cost_missing_runs": b["cost_missing_runs"],
            "completed_runs": b["completed_runs"],
            "errored_runs": b["errored_runs"],
            "median_completed_usd": _median(b["_completed_usd"]),
        })
    return {"window": item_costs["window"], "rows": rows}
