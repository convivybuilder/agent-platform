"""keel_goals — the arithmetic behind `bin/keel-goals`, one goal at a time (E3).

The Keel has four goals and, until this module, no repeatable reading of any of
them. `bin/keel-goals` is the thin CLI: it reads work items and the Library's
corrections-queue ids once over the network, then calls into this module, which
makes no network call of its own and is tested without one. Each goal gets its
own `<goal>_report` function here: `churn_report` (Goal 1, churn and collisions,
E3·1) buckets lease refusals by ISO week; `efficiency_report` (Goal 2, context
and model efficiency, E3·2) reuses `successive_windows` for its window loop;
`wip_report` (Goal 4, one thing at a time, E3·4) samples lease history hourly
instead, since it has no window to loop over; `transparency_report` (Goal 3,
whether the crew view matches live runs, E3·3) compares a ground-truth sample
the CLI takes directly against the Library's own served view, rather than
computing anything from a window. All four share the CLI's subcommand
dispatch and report shape (`--entity`, `--json`, an explicit
`cannot_be_measured`).

Goal 2's reading leans entirely on `cost_join.build_item_costs` and
`cost_join.build_outcome_table`, which read run directories under
`telemetry.RUNS_ROOT` — never the Library's own ledger (ADR-0020 makes the
ledger authoritative; the E16 ledger-match clause is not yet met). A run
directory older than `run_retention.PRUNE_DAYS` is deleted outright, so a
window that starts before that cutoff is reported as pruned without touching
run directories at all, rather than as a window that happened to find nothing.

EVERY READING IS SCOPED TO ONE ENTITY (platform/decisions/0099 item 10). The
Bosun's own Library credential carries `all_entities`, so a work item or a run
directory belonging to any entity this Keel runs crews for can show up in what
this module reads. `efficiency_report`'s required `entity` argument is the
only boundary that keeps one entity's spend out of another's reading: every
run node is matched to its repo's registered crew and that crew's entity
(`review_launch._crew_and_entity_for_repo`, never a second derivation of that
lookup), and every work item (and every lease, through its own root item's
`product` — `wip_report`) to its own `product`'s registered entity, before
either enters any arithmetic. A row whose crew is not in the registry, or
whose crew carries no entity, is dropped rather than guessed into either
entity, and each window (or, for Goal 4, the report as a whole) reports how
many rows that was. `transparency_report` applies the identical rule to
both a run (via its own `repo`) and a co session (via the Library's own
`crew` field on a view row, or, for a ground-truth sample that carries no
`crew` of its own, the registered unit whose `home_dir` contains its
`cwd` — `_entity_for_session_cwd`).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable

import cost_join as cj
import projects
import review_launch as RL
import run_retention as RR

WINDOW_DAYS = 30

# Mirrors run_retention's own prune boundary rather than a second literal 100:
# a window that starts before this many days ago has no run directories left
# to read at all (run_retention deletes the whole day directory), so the two
# numbers must never drift apart.
PRUNE_DAYS = RR.PRUNE_DAYS


def successive_windows(now: datetime, num_windows: int,
                       window_days: int = WINDOW_DAYS) -> list[tuple[datetime, datetime]]:
    """`num_windows` consecutive, non-overlapping `window_days`-wide windows ending
    at `now`, newest first: window 0 is `[now - window_days, now)`, window 1 is
    the `window_days` before that, and so on. Shared by every goal's own report
    function, so a second goal's window loop is this call, not a second copy of it."""
    windows = []
    for i in range(num_windows):
        end = now - timedelta(days=window_days * i)
        start = end - timedelta(days=window_days)
        windows.append((start, end))
    return windows


def _pruned_reason(window_start: datetime, now: datetime,
                   prune_days: int = PRUNE_DAYS) -> str | None:
    """None when `window_start` is still inside the run-directory retention band;
    otherwise the reason a caller reports in place of reading run directories.
    Pruning deletes the whole day directory (`run_retention.py`), so a window
    that starts before the cutoff is not "empty" — it has nothing left to read."""
    if window_start < now - timedelta(days=prune_days):
        return "run directories pruned"
    return None


def _entity_for_repo(repo: str, registry_document: dict) -> str | None:
    """The entity of the crew that owns `repo`, via
    `review_launch._crew_and_entity_for_repo` — never a second derivation of
    that lookup. `None` when no crew in `registry_document` owns `repo`, or
    the owning crew carries no entity: either way, a caller must drop the
    row rather than guess which entity it belongs to."""
    found = RL._crew_and_entity_for_repo(repo, registry_document)
    if found is None:
        return None
    _, entity = found
    return entity if isinstance(entity, str) and entity else None


def _entity_for_product(product: str | None, registry_document: dict) -> str | None:
    """The entity of the crew registered under `product` (a work item's own
    `product` field, a registry project slug) — `None` when `product` names
    no registered unit, or that unit carries no entity. `registry_document`
    is the raw document (`projects.raw_document()`), so a `product` of a
    `_`-prefixed meta key (`_products`, `_scopes`, ...) never reads as a
    crew."""
    if not product or not isinstance(product, str) or product.startswith("_"):
        return None
    unit = registry_document.get(product)
    if not isinstance(unit, dict):
        return None
    entity = unit.get("entity")
    return entity if isinstance(entity, str) and entity else None


def _run_entity_filter(start: datetime, end: datetime, entity: str,
                       registry_document: dict) -> tuple[Callable[[dict], bool], int]:
    """A `cost_join.index_nodes`-shaped `node_filter` that keeps only a run
    node whose repo's registered crew entity is `entity`, plus the count of
    runs that started in `[start, end)` and were dropped (crew absent from
    the registry, or carrying no entity) rather than kept or excluded for
    belonging to a different, valid entity."""
    kept_ids: set[str] = set()
    dropped = 0
    for node in cj.index_nodes(start, end).values():
        if not cj._in_window(node, start, end):
            continue
        node_entity = _entity_for_repo(node.get("repo") or "", registry_document)
        if node_entity is None:
            dropped += 1
        elif node_entity == entity:
            kept_ids.add(node["run_id"])
    return (lambda n: n["run_id"] in kept_ids), dropped


def _split_items_by_entity(items: list[dict], entity: str,
                           registry_document: dict) -> tuple[list[dict], set[str]]:
    """`items` narrowed to those whose `product` resolves to `entity`, plus
    the ids of items dropped (`product` names no registered crew, or that
    crew carries no entity) rather than kept or excluded for naming a
    different, valid entity's crew."""
    kept: list[dict] = []
    dropped_ids: set[str] = set()
    for it in items:
        item_entity = _entity_for_product(it.get("product"), registry_document)
        if item_entity is None:
            dropped_ids.add(it["id"])
        elif item_entity == entity:
            kept.append(it)
    return kept, dropped_ids


def _lane_fixed_item_totals(item_costs: dict) -> dict[str, dict]:
    """Per lane: attributed spend across every item with a run in this window,
    and the count of distinct items FIXED in that lane, each item counted once
    regardless of how many runs or agents touched it. Never sum
    `build_outcome_table`'s own `fixed_items` across its agent x model x class
    rows: an item a coder and a reviewer both worked appears in both agents'
    rows, so that sum double-counts it. `cost_per_fixed_item` is the headline
    figure (E3·2's "cost per unit of work delivered"); it is `None` when the
    lane's spend is unmeasured (an unpriced model or a missing cost record) or
    when no item in the lane was fixed in this window, never a false $0."""
    totals: dict[str, float | None] = {}
    fixed_items: dict[str, int] = {}
    cost_missing_runs: dict[str, int] = {}
    unpriced_models: dict[str, set[str]] = {}
    for row in item_costs["items"]:
        if not row["run_count"]:
            continue
        for lane, lb in row["by_billing_source"].items():
            totals[lane] = cj._plus(totals.get(lane, 0.0), lb["usd"])
            cost_missing_runs[lane] = cost_missing_runs.get(lane, 0) + lb["cost_missing_runs"]
            unpriced_models.setdefault(lane, set()).update(lb["unpriced_models"])
            if row["state"] == "fixed" and lb["usd"] is not None:
                fixed_items[lane] = fixed_items.get(lane, 0) + 1
    return {
        lane: {
            "usd": totals[lane],
            "cost_missing_runs": cost_missing_runs.get(lane, 0),
            "unpriced_models": sorted(unpriced_models.get(lane, set())),
            "fixed_items": fixed_items.get(lane, 0),
            "cost_per_fixed_item": (
                round(totals[lane] / fixed_items[lane], 6)
                if totals[lane] is not None and fixed_items.get(lane)
                else None),
        }
        for lane in sorted(totals)
    }


def _efficiency_window(start: datetime, end: datetime, now: datetime, items: list[dict],
                       queue_ids: set[str] | None, entity: str,
                       registry_document: dict) -> dict:
    """One Goal 2 reading for `[start, end)`, scoped to `entity`: the headline
    cost-per-fixed-item by lane, the agent x model x class table
    (`cost_join.build_outcome_table`, reused rather than re-derived), the share
    of runs that carried a work item, and the share of attributed items not
    yet finished — the four figures E3·2's Done-when names. Pruned windows
    report that and nothing else, reading no run directory.

    Every run node and every item is resolved to an entity and dropped, kept
    or excluded before either reaches `cost_join` (`_run_entity_filter`,
    `_split_items_by_entity`) — `dropped_runs`/`dropped_items` count the
    dropped ones; an excluded row (a different, valid entity) is silent,
    the same way a row entity doesn't own ever was."""
    reason = _pruned_reason(start, now)
    if reason:
        return {"start": start.isoformat(), "end": end.isoformat(),
                "cannot_be_measured": True, "reason": reason,
                "headline": {}, "table": [], "coverage": None,
                "share_runs_with_work_item": None,
                "share_attributed_items_not_finished": None,
                "dropped_runs": 0, "dropped_items": 0}

    node_filter, dropped_runs = _run_entity_filter(start, end, entity, registry_document)
    kept_items, dropped_item_ids = _split_items_by_entity(items, entity, registry_document)

    dropped_items = 0
    if dropped_item_ids:
        all_item_costs = cj.build_item_costs(start, end, items)
        dropped_items = sum(1 for row in all_item_costs["items"]
                            if row["run_count"] and row["id"] in dropped_item_ids)

    item_costs = cj.build_item_costs(start, end, kept_items, node_filter=node_filter)
    outcome = cj.build_outcome_table(start, end, kept_items, queue_ids, node_filter=node_filter)

    run_count = item_costs["run_count"]
    share_with_item = (
        round((run_count - item_costs["unattributed"]["count"]) / run_count, 6)
        if run_count else None)

    attributed = [row for row in item_costs["items"] if row["run_count"]]
    unfinished = sum(1 for row in attributed if row["state"] not in cj._FINISHED_STATES)
    share_unfinished = round(unfinished / len(attributed), 6) if attributed else None

    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "cannot_be_measured": outcome["cannot_be_measured"],
        "reason": outcome["reason"],
        "headline": _lane_fixed_item_totals(item_costs),
        "table": outcome["rows"],
        "coverage": outcome["coverage"],
        "share_runs_with_work_item": share_with_item,
        "share_attributed_items_not_finished": share_unfinished,
        "dropped_runs": dropped_runs,
        "dropped_items": dropped_items,
    }


def efficiency_report(items: list[dict], queue_ids: set[str] | None, *, entity: str,
                      now: datetime | None = None, num_windows: int = 3) -> dict:
    """Goal 2, context and model efficiency, scoped to `entity`: `num_windows`
    consecutive 30-day windows ending at `now` (default the current time),
    each built by `_efficiency_window` against the one registry document
    (`projects.raw_document()`) every window's entity filter is checked
    against. The chronologically EARLIEST window that is not
    `cannot_be_measured` is marked `baseline` — `keel-goal-baselines` records
    that no Goal 2 baseline existed before attribution was built, so the first
    window this tool can actually measure is the one to compare later readings
    against, not necessarily the most recent window in the list."""
    now = now or datetime.now(timezone.utc)
    registry_document = projects.raw_document()
    windows = [_efficiency_window(start, end, now, items, queue_ids, entity, registry_document)
              for start, end in successive_windows(now, num_windows)]
    for w in windows:
        w["baseline"] = False
    earliest_measurable = next(
        (w for w in reversed(windows) if not w["cannot_be_measured"]), None)  # oldest first
    if earliest_measurable is not None:
        earliest_measurable["baseline"] = True
    return {"goal": "efficiency", "window_days": WINDOW_DAYS, "entity": entity,
           "windows": windows}


# --- Goal 4: one thing at a time (E3·4) ---------------------------------------

# Deck's own E8, "Deck draws the project's plan and its corrections queue from
# the Chart House" (issue_01M0NWVHMT4DQYMX6D40CE03A2), resolved at this UTC
# instant — 2026-08-27 19:27 MST. Marked on every Goal 4 series as the ship
# date; `DECK_SHIP_DATE_ALTERNATIVE` is Deck's later E10 for the before/after
# mean given against both, per the build plan.
DECK_SHIP_DATE = datetime(2026, 8, 28, 2, 27, 44, tzinfo=timezone.utc)

# Deck's E10, "Crew stats — a line per agent in flight, whatever materialized
# it" (issue_01M0NWW3R742YGQZF9KBYHW8GQ), resolved at this UTC instant —
# 2026-09-15 23:45 MST.
DECK_SHIP_DATE_ALTERNATIVE = datetime(2026, 9, 16, 6, 45, 42, tzinfo=timezone.utc)


def _is_written_lease(lease: dict) -> bool:
    """True for a one-write hold taken and released in the same second
    (ADR-0076) — excluded outright before a lease ever enters this goal's
    arithmetic, since it was never really "held" in the sense Goal 4
    measures."""
    return lease.get("release_reason") == "written"


def _lease_interval(lease: dict, now: datetime) -> tuple[datetime, datetime] | None:
    """`(start, end)` for one lease's own hold on its root item, or `None` when
    its `taken_at` cannot be read at all. A lease with a `release_reason` ends
    at `released_at` (an explicit release). A `dead` lease with none ends at
    its last heartbeat — it expired unseen rather than being released, so
    `expires_at` or `now` would both overstate how long it was actually held.
    Everything else (live, not dead) is held through `now` itself: `end` is
    one microsecond PAST `now` rather than `now` exactly, so the half-open
    `start <= t < end` an hourly sample tests still counts a still-live
    lease as held at the sample landing exactly on `now`, the reading's own
    instant, rather than excluding the one point where that matters most."""
    start = cj.parse_iso(lease.get("taken_at"))
    if start is None:
        return None
    if lease.get("release_reason"):
        end = cj.parse_iso(lease.get("released_at")) or now
    elif lease.get("dead"):
        end = cj.parse_iso(lease.get("heartbeat_at")) or start
    else:
        end = now + timedelta(microseconds=1)
    return start, end


def _hourly_samples(intervals: list[tuple[datetime, datetime, str]],
                    now: datetime) -> list[tuple[datetime, int]]:
    """`(timestamp, distinct_root_count)` at every hour from the floor of the
    earliest `start` in `intervals` through `now`, inclusive — one product's
    own series. Two leases sharing a `root_id` (an epic lease and an item
    lease nested under it) count that root once, never twice: the count at
    each hour is the size of the SET of root ids with an interval covering
    it, not the number of intervals."""
    if not intervals:
        return []
    t = min(start for start, _, _ in intervals).replace(minute=0, second=0, microsecond=0)
    samples = []
    while t <= now:
        samples.append((t, len({root for start, end, root in intervals if start <= t < end})))
        t += timedelta(hours=1)
    return samples


def _daily_mean_max(samples: list[tuple[datetime, int]]) -> list[dict]:
    """One product's hourly `samples`, folded to a daily mean and maximum —
    the readings document's own per-product series shape."""
    by_day: dict[str, list[int]] = {}
    for t, count in samples:
        by_day.setdefault(t.date().isoformat(), []).append(count)
    return [{"date": day, "mean": round(sum(counts) / len(counts), 6), "max": max(counts)}
           for day, counts in sorted(by_day.items())]


def _mean_before_after(samples: list[tuple[datetime, int]],
                       cutoff: datetime) -> tuple[float | None, float | None]:
    """The mean hourly count strictly before `cutoff`, and from `cutoff`
    onward — `None` on either side with no sample there, never a false 0."""
    before = [count for t, count in samples if t < cutoff]
    after = [count for t, count in samples if t >= cutoff]
    return (round(sum(before) / len(before), 6) if before else None,
           round(sum(after) / len(after), 6) if after else None)


def wip_report(leases: list[dict], items: list[dict], *, entity: str,
               now: datetime | None = None) -> dict:
    """Goal 4, one thing at a time, scoped to `entity`: the daily mean and
    maximum of distinct root items held per product, from the earliest
    retained lease through `now`, with Deck's ship date (and its later
    alternative) marked by the before/after mean each gives.

    Every lease is resolved to an entity through its OWN root item's
    `product` (`_entity_for_product`, never a second derivation) before
    anything else is decided about it, including whether it is `written`:
    a lease whose root resolves to a different, valid entity is out of
    scope for this reading and is counted in neither `dropped_leases` nor
    `excluded_leases`, however it looks. A lease whose root item cannot be
    found, or whose product carries no entity, is dropped — `dropped_leases`
    counts how many — since it cannot be shown to belong elsewhere. Only a
    lease that DOES resolve to `entity` and is `written` (ADR-0076, a
    one-write hold taken and released in the same second) is excluded
    (`excluded_leases`), since it was never really "held" in the sense this
    goal measures.

    `cannot_be_measured` is set, with a reason, only when NO lease survives
    that filter at all — there is then no series to report, for any product.
    A product whose own earliest surviving lease starts on or after a Deck
    ship date still gets a series; only that date's `mean_before_deck_ship`
    (or its `_alternative`) reads `None`, paired with the reason naming when
    its own history begins."""
    now = now or datetime.now(timezone.utc)
    registry_document = projects.raw_document()
    item_product = {it["id"]: it.get("product") for it in items}

    dropped_leases = 0
    excluded_leases = 0
    by_product_intervals: dict[str, list[tuple[datetime, datetime, str]]] = {}
    for lease in leases:
        root_id = lease.get("root_id")
        product = item_product.get(root_id)
        lease_entity = _entity_for_product(product, registry_document)
        if lease_entity is None:
            dropped_leases += 1
            continue
        if lease_entity != entity:
            continue
        if _is_written_lease(lease):
            excluded_leases += 1
            continue
        interval = _lease_interval(lease, now)
        if interval is None:
            continue
        start, end = interval
        by_product_intervals.setdefault(product, []).append((start, end, root_id))

    if not by_product_intervals:
        return {
            "goal": "wip", "entity": entity,
            "deck_ship_date": DECK_SHIP_DATE.isoformat(),
            "deck_ship_date_alternative": DECK_SHIP_DATE_ALTERNATIVE.isoformat(),
            "cannot_be_measured": True,
            "reason": f"lease history begins {now.isoformat()}",
            "dropped_leases": dropped_leases, "excluded_leases": excluded_leases,
            "by_product": {},
        }

    by_product = {}
    for product, intervals in sorted(by_product_intervals.items()):
        samples = _hourly_samples(intervals, now)
        history_start = samples[0][0].isoformat()
        mean_before, mean_after = _mean_before_after(samples, DECK_SHIP_DATE)
        mean_before_alt, mean_after_alt = _mean_before_after(samples, DECK_SHIP_DATE_ALTERNATIVE)
        by_product[product] = {
            "daily": _daily_mean_max(samples),
            "history_start": history_start,
            "mean_before_deck_ship": mean_before,
            "mean_after_deck_ship": mean_after,
            "reason_before_deck_ship": (
                None if mean_before is not None else f"lease history begins {history_start}"),
            "mean_before_deck_ship_alternative": mean_before_alt,
            "mean_after_deck_ship_alternative": mean_after_alt,
            "reason_before_deck_ship_alternative": (
                None if mean_before_alt is not None
                else f"lease history begins {history_start}"),
        }

    return {
        "goal": "wip", "entity": entity,
        "deck_ship_date": DECK_SHIP_DATE.isoformat(),
        "deck_ship_date_alternative": DECK_SHIP_DATE_ALTERNATIVE.isoformat(),
        "cannot_be_measured": False, "reason": None,
        "dropped_leases": dropped_leases, "excluded_leases": excluded_leases,
        "by_product": by_product,
    }


# --- Goal 1: churn and collisions (E3·1) --------------------------------------

# The pre-lease baseline the build plan names: 18 of 580 items filed were
# later marked `duplicate`, as of this date. Recorded as a FLOOR, since lease
# refusals exist to catch a collision before it is ever filed, which the
# pre-lease world had no way to do — a true improvement should show the
# label rate falling below this, never resting on it.
LABEL_RATE_BASELINE = {"rate": round(18 / 580, 6), "duplicates": 18, "total": 580,
                       "as_of": "2026-08-04", "is_floor": True}

# The Library has not yet taken a semantic-cluster reading over any cohort
# (the baseline's own method, at the four recorded thresholds) — until it
# has, this is the only honest value for that field, never a guessed number
# or a silent omission.
SEMANTIC_RATE_UNMEASURED = "cannot be measured: semantic reading not yet taken by the Library"


def _iso_week_key(at: datetime) -> str:
    """`at`'s own ISO year and week, as `"<year>-W<week>"` — the bucket key
    `_weekly_refusal_counts` groups a refusal under."""
    year, week, _ = at.isocalendar()
    return f"{year}-W{week:02d}"


def _weekly_refusal_counts(refusals: list[dict]) -> list[dict]:
    """One entry per ISO week that saw at least one of `refusals`, oldest
    first: its total count, and that same count broken down by `product`
    and by `blocks_by` — never summed across weeks, each week's own counts
    stand alone. A refusal whose own `at` cannot be parsed is left out
    rather than guessed into a week it may not belong to."""
    by_week: dict[str, dict] = {}
    for r in refusals:
        at = cj.parse_iso(r.get("at"))
        if at is None:
            continue
        week = by_week.setdefault(_iso_week_key(at),
                                  {"count": 0, "by_product": {}, "by_blocks_by": {}})
        week["count"] += 1
        product = r.get("product") or "unknown"
        week["by_product"][product] = week["by_product"].get(product, 0) + 1
        blocks_by = r.get("blocks_by") or "unknown"
        week["by_blocks_by"][blocks_by] = week["by_blocks_by"].get(blocks_by, 0) + 1
    return [{"week": key, **by_week[key]} for key in sorted(by_week)]


def _label_rate_by_filing_month(items: list[dict], series_start: datetime) -> dict[str, dict]:
    """The label duplicate rate (items now `duplicate` over items filed that
    month) for every filing-month cohort from `series_start` onward — an
    item filed before the refusal series began sits outside the window this
    reading compares against, the same way a run before `cj.RUNS_ROOT`'s own
    retention cutoff is for Goal 2."""
    by_month: dict[str, dict] = {}
    for it in items:
        filed = cj.parse_iso(it.get("created_at"))
        if filed is None or filed < series_start:
            continue
        month = by_month.setdefault(f"{filed.year:04d}-{filed.month:02d}",
                                    {"total": 0, "duplicates": 0})
        month["total"] += 1
        if it.get("state") == "duplicate":
            month["duplicates"] += 1
    return {month: {**m, "rate": round(m["duplicates"] / m["total"], 6) if m["total"] else None}
           for month, m in sorted(by_month.items())}


def _unmeasurable_churn(entity: str, reason: str, *, dropped_refusals: int = 0) -> dict:
    """The shared `cannot_be_measured` shape `churn_report` returns whenever
    it has no refusal to anchor a series on — nothing downstream (the weekly
    series, the label-rate cohort window, which is itself bounded by the
    first refusal's own date) can be built without one."""
    return {
        "goal": "churn", "entity": entity, "cannot_be_measured": True, "reason": reason,
        "series_start": None, "dropped_refusals": dropped_refusals, "dropped_items": 0,
        "weekly": [], "label_rate_by_month": {}, "label_rate_baseline": LABEL_RATE_BASELINE,
        "semantic_rate": SEMANTIC_RATE_UNMEASURED,
    }


def churn_report(refusals: list[dict] | None, items: list[dict], *, entity: str,
                 now: datetime | None = None) -> dict:
    """Goal 1, churn and collisions, scoped to `entity`: weekly lease-refusal
    counts (by `product` and by `blocks_by`) from the first recorded refusal
    through now, and the label duplicate rate per filing-month cohort since
    that same date, beside its pre-lease baseline. The semantic duplicate
    rate is always `SEMANTIC_RATE_UNMEASURED`: that reading is the Library's
    own, taken by hand over the live vectors, never by this script.

    `refusals=None` means the caller could not read `/lease-refusals` at all
    (`issue_client.list_lease_refusals` raised `IssueQueueUnavailable`) —
    reported as `cannot_be_measured` rather than an empty series, since this
    whole reading is anchored to the first refusal's own date, which is
    unknown without it. Refusals before Phase 2 slice 4 are permanently
    gone, so that first recorded date — never slice 4's own date — is what
    `series_start` names.

    Every refusal is resolved to an entity through its OWN `product`
    (`_entity_for_product`, never a second derivation), the same rule
    `wip_report` applies to a lease through its root item: a refusal whose
    product is absent from the registry, or carries no entity, is dropped
    rather than guessed into either entity, and `dropped_refusals` counts
    how many. Every item is resolved the same way `_split_items_by_entity`
    already does for Goal 2's own reading."""
    now = now or datetime.now(timezone.utc)
    if refusals is None:
        return _unmeasurable_churn(entity, "cannot read lease refusals from the Library")

    registry_document = projects.raw_document()
    kept_refusals: list[dict] = []
    dropped_refusals = 0
    for r in refusals:
        r_entity = _entity_for_product(r.get("product"), registry_document)
        if r_entity is None:
            dropped_refusals += 1
        elif r_entity == entity:
            kept_refusals.append(r)

    ats = [at for at in (cj.parse_iso(r.get("at")) for r in kept_refusals) if at is not None]
    if not ats:
        return _unmeasurable_churn(entity, "no lease refusal recorded for this entity",
                                   dropped_refusals=dropped_refusals)

    series_start = min(ats)
    kept_items, dropped_item_ids = _split_items_by_entity(items, entity, registry_document)

    return {
        "goal": "churn", "entity": entity, "cannot_be_measured": False, "reason": None,
        "series_start": series_start.isoformat(),
        "dropped_refusals": dropped_refusals, "dropped_items": len(dropped_item_ids),
        "weekly": _weekly_refusal_counts(kept_refusals),
        "label_rate_by_month": _label_rate_by_filing_month(kept_items, series_start),
        "label_rate_baseline": LABEL_RATE_BASELINE,
        "semantic_rate": SEMANTIC_RATE_UNMEASURED,
    }


# --- Goal 3: transparency (E3·3) ----------------------------------------------

# `GET /runs`/`GET /sessions` neither page nor take a parameter
# (`platform/contracts/library-protocol` §3.7) — a reading is one request to
# each, taken at the instant `bin/keel-goals transparency` runs, compared
# against a ground-truth sample the CLI takes at that same instant. Neither
# route is the register compared against itself: both are the Library's OWN
# forward of it, through its cache, its privacy filter and its cwd
# resolution — the layers this goal exists to catch a disagreement in.


def _rate(matched: int, total: int) -> float | None:
    """`matched / total`, or `None` when `total` is zero — never a false 0%
    or 100% for a check this sample had no occasion to run."""
    return round(matched / total, 6) if total else None


def _crew_for_cwd(cwd: str | None, registry_document: dict) -> str | None:
    """Which registered unit's own `home_dir` contains `cwd` — this goal's
    own analogue of `bin/run-register-api`'s `_project_slug_for_cwd` (that
    function is private to a different file, built against a per-request
    registry snapshot this reading does not share). Walks from `cwd`
    upward to the first ancestor that matches a registered home exactly,
    resolving each unit's own `home_dir` through `projects.registry_home`.
    `None` for a non-string/empty `cwd`, for a unit whose `home_dir` cannot
    be resolved (`registry_home` raising on a malformed value), or when
    nothing registered contains it — the same fail-closed posture every
    other `_entity_for_*` lookup in this module takes on a value it cannot
    place."""
    if not isinstance(cwd, str) or not cwd:
        return None
    homes: dict[str, str] = {}
    for slug, unit in registry_document.items():
        if slug.startswith("_") or not isinstance(unit, dict):
            continue
        home_dir = unit.get("home_dir")
        if not isinstance(home_dir, str) or not home_dir:
            continue
        try:
            homes[slug] = str(projects.registry_home(home_dir)).rstrip("/")
        except ValueError:
            continue
    here = cwd.rstrip("/")
    seen = 0
    while here and seen < 64:
        for slug, home in homes.items():
            if here == home:
                return slug
        parent, _, _ = here.rpartition("/")
        if not parent or parent == here:
            return None
        here = parent
        seen += 1
    return None


def _entity_for_session_cwd(cwd: str | None, registry_document: dict) -> str | None:
    """The entity of the crew whose `home_dir` contains `cwd` — a live co
    session carries no `product` or `repo` of its own to resolve an entity
    from, only its working directory. The Library's own `/sessions` view
    answers a row's `crew` directly, so a VIEW row is resolved through
    `_entity_for_product` instead, the same lookup every other registry-
    slug resolution in this module already uses; this is only for a
    ground-truth sample, which carries no `crew` of its own."""
    slug = _crew_for_cwd(cwd, registry_document)
    if slug is None:
        return None
    return _entity_for_product(slug, registry_document)


def _index_by_entity(rows: list[dict], key: str, entity: str, registry_document: dict,
                     *, resolve: Callable[[dict], "str | None"]) -> tuple[dict[str, dict], int]:
    """`rows` keyed by `row[key]`, kept only when `resolve(row)` names
    `entity`; plus the count dropped (resolved to no entity at all).
    Shared by every ground-truth/view index below, runs and sessions
    alike, rather than the same keep-or-drop loop written out four times."""
    kept: dict[str, dict] = {}
    dropped = 0
    for row in rows:
        row_entity = resolve(row)
        if row_entity is None:
            dropped += 1
        elif row_entity == entity:
            kept[row[key]] = row
    return kept, dropped


def _ground_truth_runs(run_samples: list[dict], entity: str,
                       registry_document: dict) -> tuple[dict[str, dict], int]:
    return _index_by_entity(
        run_samples, "run_id", entity, registry_document,
        resolve=lambda row: _entity_for_repo(row.get("repo") or "", registry_document))


def _view_runs(runs_view: dict, entity: str,
               registry_document: dict) -> tuple[dict[str, dict], int]:
    return _index_by_entity(
        runs_view.get("runs") or [], "run_id", entity, registry_document,
        resolve=lambda row: _entity_for_repo(row.get("repo") or "", registry_document))


def _ground_truth_sessions(session_samples: list[dict], entity: str,
                           registry_document: dict) -> tuple[dict[str, dict], int]:
    return _index_by_entity(
        session_samples, "session", entity, registry_document,
        resolve=lambda row: _entity_for_session_cwd(row.get("cwd"), registry_document))


def _view_sessions(sessions_view: dict, entity: str,
                   registry_document: dict) -> tuple[dict[str, dict], int]:
    return _index_by_entity(
        sessions_view.get("sessions") or [], "session", entity, registry_document,
        resolve=lambda row: _entity_for_product(row.get("crew"), registry_document))


def _presence_and_ghosts(live: dict, view: dict) -> dict:
    """Presence (every live id appears in the view) and no-ghosts (every id
    the view shows names something actually live), scored over the SAME
    two independently-built id sets from opposite directions — never the
    register compared against itself (this section's own module-level
    comment), since `live` and `view` are two separately-resolved sources:
    a ground-truth sample and the Library's own served view."""
    live_ids, view_ids = set(live), set(view)
    present = live_ids & view_ids
    return {
        "presence": {"matched": len(present), "total": len(live_ids),
                    "rate": _rate(len(present), len(live_ids))},
        "no_ghosts": {"matched": len(present), "total": len(view_ids),
                     "rate": _rate(len(present), len(view_ids))},
        "missing_ids": sorted(live_ids - view_ids),
        "ghost_ids": sorted(view_ids - live_ids),
    }


def _runs_state(ground_truth: dict, view: dict) -> dict:
    """Whether the view's own `holds` (the item a run's live lease is
    rooted at, or null) matches this sample's own lease ground truth
    (`held_root_id` — matched by run_id from `GET /leases?state=live` at
    sample time, `bin/keel-goals`'s own sampler), scored only over a run
    present in both sides — a run absent from either is already counted by
    presence/no_ghosts, not scored a second time here."""
    present = set(ground_truth) & set(view)
    matched = sum(1 for run_id in present
                 if ground_truth[run_id].get("held_root_id") == view[run_id].get("holds"))
    return {"matched": matched, "total": len(present), "rate": _rate(matched, len(present))}


def _sessions_state(ground_truth: dict, view: dict) -> dict:
    """Whether the view's own `progressing` matches a FRESH
    `session_state.session_state()` read's own `progressing` — computed
    against `PROGRESS_WINDOW_SECONDS`, the same threshold a session's own
    hook-log activity is already judged against, never a second one
    invented here — scored only over a session present in both sides."""
    present = set(ground_truth) & set(view)
    matched = sum(1 for name in present
                 if ground_truth[name].get("progressing") == view[name].get("progressing"))
    return {"matched": matched, "total": len(present), "rate": _rate(matched, len(present))}


def _sessions_freshness(ground_truth: dict, view: dict) -> dict:
    """Whether the view's own `working_on.stale` matches a fresh
    `session_state.working_on()` read's own `stale` — computed against
    `WORKING_ON_STALE_SECONDS` — scored only over a session present in
    both sides AND whose ground truth actually carries a `working_on`
    line (`working_on_text` not `None`): a session with no line at all has
    nothing for this check to call stale or fresh."""
    present = [name for name in (set(ground_truth) & set(view))
              if ground_truth[name].get("working_on_text") is not None]
    matched = sum(1 for name in present
                 if ground_truth[name].get("working_on_stale")
                 == (view[name].get("working_on") or {}).get("stale"))
    return {"matched": matched, "total": len(present), "rate": _rate(matched, len(present))}


def _combine_checks(*checks: dict) -> dict:
    """Two or more `{"matched", "total", "rate"}` checks, pooled into one
    — the `overall` figure beside each layer's own, never a second,
    disagreeing arithmetic path."""
    matched = sum(c["matched"] for c in checks)
    total = sum(c["total"] for c in checks)
    return {"matched": matched, "total": total, "rate": _rate(matched, total)}


def _unmeasurable_transparency(entity: str, now: datetime, reason: str) -> dict:
    """The shared `cannot_be_measured` shape `transparency_report` returns
    whenever the crew view itself could not be read or answered
    `available: false` — there is then no view to compare any ground-truth
    sample against, for either run or session."""
    return {
        "goal": "transparency", "entity": entity, "sampled_at": now.isoformat(),
        "cannot_be_measured": True, "reason": reason,
        "dropped_runs": 0, "dropped_sessions": 0,
        "dropped_view_runs": 0, "dropped_view_sessions": 0,
        "runs": {}, "sessions": {}, "overall": {},
    }


def transparency_report(run_samples: list[dict], session_samples: list[dict],
                        runs_view: "dict | None", sessions_view: "dict | None", *,
                        entity: str, now: datetime | None = None) -> dict:
    """Goal 3, transparency, scoped to `entity`: whether the Library's
    `GET /runs`/`GET /sessions` crew view (`runs_view`/`sessions_view` —
    `issue_client.get_runs_view`/`get_sessions_view`) matches what this
    sample's own ground truth found live at the SAME instant. Scores four
    checks, two layers apiece where the view carries a field to check them
    against: presence and no-ghosts for both runs and sessions; state
    (`_runs_state`/`_sessions_state`) for both too; freshness
    (`_sessions_freshness`) for sessions only, since a run carries no
    `working_on` line of its own.

    `run_samples`/`session_samples` are `bin/keel-goals`'s own direct
    observations, each already carrying its ground truth: a run's
    `held_root_id` (its live lease, matched by run_id) and `working` (its
    `tool_calls.jsonl` last-entry age against `PROGRESS_WINDOW_SECONDS`,
    reported in the `runs` block but not scored — `GET /runs` carries no
    working/idle field of its own to compare it against); a session's
    `progressing` and `working_on_text`/`working_on_stale`
    (`session_state.session_state`/`working_on`, which compute both
    against the SAME two thresholds this reading invents neither of).

    `runs_view`/`sessions_view` is `None` when the caller could not read
    that route at all (`issue_client.IssueQueueUnavailable`), and this
    reads `cannot_be_measured` when either one answers `available: false`
    too — the Library's own documented state for "the registry cannot be
    read" or "the register cannot be reached" (`library-protocol` §3.7).
    Either way this is `cannot_be_measured` rather than a report that
    looks complete with an empty or zero-agreement sample.

    Every row — ground truth AND view, runs AND sessions — is resolved to
    `entity` before it enters any count: a run via its own `repo`
    (`_entity_for_repo`, the SAME lookup `efficiency_report` already
    applies to a run directory), a session via the Library's own `crew`
    field (the view) or, carrying none of its own, its `cwd`
    (`_entity_for_session_cwd`, the ground truth). A row that resolves to
    no entity at all is dropped, and each of the four counters below
    reports how many."""
    now = now or datetime.now(timezone.utc)
    if runs_view is None or sessions_view is None:
        return _unmeasurable_transparency(
            entity, now, "cannot read the crew view from the Library")
    if not runs_view.get("available"):
        return _unmeasurable_transparency(
            entity, now, f"runs view unavailable: {runs_view.get('reason')}")
    if not sessions_view.get("available"):
        return _unmeasurable_transparency(
            entity, now, f"sessions view unavailable: {sessions_view.get('reason')}")

    registry_document = projects.raw_document()
    gt_runs, dropped_runs = _ground_truth_runs(run_samples, entity, registry_document)
    gt_sessions, dropped_sessions = _ground_truth_sessions(session_samples, entity, registry_document)
    view_runs, dropped_view_runs = _view_runs(runs_view, entity, registry_document)
    view_sessions, dropped_view_sessions = _view_sessions(sessions_view, entity, registry_document)

    runs_pg = _presence_and_ghosts(gt_runs, view_runs)
    sessions_pg = _presence_and_ghosts(gt_sessions, view_sessions)
    runs_state = _runs_state(gt_runs, view_runs)
    sessions_state = _sessions_state(gt_sessions, view_sessions)
    sessions_fresh = _sessions_freshness(gt_sessions, view_sessions)

    working = sum(1 for row in gt_runs.values() if row.get("working") is True)
    idle = sum(1 for row in gt_runs.values() if row.get("working") is False)

    return {
        "goal": "transparency", "entity": entity, "sampled_at": now.isoformat(),
        "cannot_be_measured": False, "reason": None,
        "dropped_runs": dropped_runs, "dropped_sessions": dropped_sessions,
        "dropped_view_runs": dropped_view_runs, "dropped_view_sessions": dropped_view_sessions,
        "runs": {
            "live_count": len(gt_runs), "view_count": len(view_runs),
            "working": working, "idle": idle,
            "presence": runs_pg["presence"], "no_ghosts": runs_pg["no_ghosts"],
            "state": runs_state,
            "missing_run_ids": runs_pg["missing_ids"], "ghost_run_ids": runs_pg["ghost_ids"],
        },
        "sessions": {
            "live_count": len(gt_sessions), "view_count": len(view_sessions),
            "presence": sessions_pg["presence"], "no_ghosts": sessions_pg["no_ghosts"],
            "state": sessions_state, "freshness": sessions_fresh,
            "missing_sessions": sessions_pg["missing_ids"],
            "ghost_sessions": sessions_pg["ghost_ids"],
        },
        "overall": {
            "presence": _combine_checks(runs_pg["presence"], sessions_pg["presence"]),
            "no_ghosts": _combine_checks(runs_pg["no_ghosts"], sessions_pg["no_ghosts"]),
            "state": _combine_checks(runs_state, sessions_state),
            "freshness": sessions_fresh,
        },
    }
