"""keel_goals — the E3·2 arithmetic behind `bin/keel-goals efficiency`.

The window loop and the headline figure are tested here directly against
`cost_join` (no network); the CLI section below covers only what `bin/keel-goals`
adds on top: fetching items/queue ids through `issue_client`, argv, and --json.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import cost_join as cj
import crew_registration as CR
import issue_client as IC
import keel_goals as KG
import projects
import pytest
import registry as REG
import session_lifecycle as SL
import session_state as SS
import telemetry as T

NOW = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)

ENTITY = "default"


def _item(item_id, *, product="widget", state="open", type="task", parent_id=None,
         created_at=None):
    return {"id": item_id, "product": product, "state": state, "title": item_id,
            "pr_url": None, "pr_repo": None, "pr": None, "type": type, "parent_id": parent_id,
            "created_at": created_at}


def _refusal(refusal_id, *, at, product="widget", blocks_by="holder-1",
            requester="requester-1", actor="requester-1", blocking_holder="holder-1",
            blocking_lease_id="lease-1", blocking_root_id="issue_root",
            blocking_taken_for="issue_root", requested_item_id="issue_root"):
    """A synthetic lease-refusal row, shaped per `platform/contracts/library-
    protocol` §3.7."""
    return {"id": refusal_id, "at": at, "product": product, "blocks_by": blocks_by,
            "requester": requester, "actor": actor, "blocking_holder": blocking_holder,
            "blocking_lease_id": blocking_lease_id, "blocking_root_id": blocking_root_id,
            "blocking_taken_for": blocking_taken_for, "requested_item_id": requested_item_id}


def _lease(root_id, *, taken_at, run_id="run-1", holder="holder-1", dead=False,
          heartbeat_at=None, expires_at=None, release_reason=None, released_at=None):
    """A synthetic lease row, shaped like `_shape_lease` (`bin/mcp-ops-server`):
    `heartbeat_at` defaults to `taken_at` (a lease that has never been seen
    again since it was taken) unless a test gives it its own, later value."""
    return {"id": f"lease_{root_id}_{run_id}", "root_id": root_id, "taken_for": root_id,
            "holder": holder, "run_id": run_id, "taken_at": taken_at,
            "heartbeat_at": heartbeat_at or taken_at, "expires_at": expires_at,
            "dead": dead, "release_reason": release_reason, "released_at": released_at}


def _mk_run(runs_root, date, run_id, *, agent="coder", issue=None,
           billing_source="subscription_credit", model="claude-sonnet-4-6",
           usd=1.0, unpriced=False, started=None, repo="widget"):
    d = runs_root / date / run_id
    d.mkdir(parents=True)
    meta = {"run_id": run_id, "agent": agent, "model": model, "repo": repo, "task": "",
            "parent_run": None, "profile": "", "started_at": started or f"{date}T08:00:00Z",
            "billing_source": billing_source}
    if issue is not None:
        meta["issue"] = issue
    (d / "meta.json").write_text(json.dumps(meta))
    by_model = {model: {"usd": usd, "unpriced": True}} if unpriced else {model: {"usd": usd}}
    (d / "cost.json").write_text(json.dumps({"usd": usd, "by_model": by_model}))
    (d / "outcome.json").write_text(json.dumps({"exit_status": "completed"}))
    return d


def _write_registry(monkeypatch, tmp_path, entries):
    """Point `projects.PROJECTS_JSON` at a registry this test wrote, clearing
    `_load_raw`'s cache on both ends — mirrors `test_run_register_api.py`'s
    own `projects_registry` fixture, local here since this file's tests write
    a different shape (an `entity` key) than that one's."""
    path = tmp_path / "projects.json"
    path.write_text(json.dumps(entries))
    monkeypatch.setattr(projects, "PROJECTS_JSON", path)
    projects._load_raw.cache_clear()


@pytest.fixture(autouse=True)
def _widget_entity_registry(monkeypatch, tmp_path):
    """Every test below that doesn't build its own registry dispatches runs
    and items against the synthetic `widget` repo/product. Give `widget` one
    registry row, entity `default` (this file's own `ENTITY`), so those tests
    read the same figures they did before `--entity` existed — a row that
    resolves to no entity would otherwise read as dropped rather than kept.

    Also points `crew_registration._INSTALL_JSON_PATH` at a file that does
    not exist, the way `test_crew_registration.py` does, so `--entity
    default`'s own validation reads the one-entity fallback (`["default"]`)
    rather than whatever entities this machine's real `/opt/builder/
    install.json` happens to declare."""
    _write_registry(monkeypatch, tmp_path, {
        "widget": {
            "class": "project", "display": "Widget", "owner": "test-owner",
            "home_dir": "<root>/widget", "dirs": [], "crew": "widget",
            "lifecycle": "active", "products": [], "repos": ["widget"],
            "aliases": [], "kb": "local", "entity": ENTITY,
        },
    })
    monkeypatch.setattr(CR, "_INSTALL_JSON_PATH", tmp_path / "no-such-install.json")


@pytest.fixture
def kg_root(tmp_path, monkeypatch):
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    monkeypatch.setattr(cj, "RUNS_ROOT", runs)
    return runs


# --- successive_windows -------------------------------------------------------


def test_successive_windows_are_consecutive_non_overlapping_and_newest_first():
    windows = KG.successive_windows(NOW, 3)
    assert len(windows) == 3
    assert windows[0] == (NOW - timedelta(days=30), NOW)
    # Each window's end is the previous window's start — no gap, no overlap.
    for (s0, e0), (s1, e1) in zip(windows, windows[1:]):
        assert e1 == s0
        assert e0 - s0 == e1 - s1 == timedelta(days=30)


# --- pruning -------------------------------------------------------------------


def _stub_cost_join_calls(monkeypatch):
    """Record every (start, end) `cost_join.build_item_costs`/`build_outcome_table`
    is called with, returning a minimal valid shape rather than touching a run
    root at all."""
    calls = []

    def fake_item_costs(start, end, items, *, node_filter=None):
        calls.append((start, end))
        return {"window": {"start": start.isoformat(), "end": end.isoformat()},
                "run_count": 0, "items": [], "disagreements": 0,
                "unattributed": {"count": 0, "run_ids": [], "by_reason": {},
                                 "by_billing_source": {}}}

    def fake_outcome_table(start, end, items, queue_ids, *, node_filter=None):
        return {"window": {"start": start.isoformat(), "end": end.isoformat()},
                "rows": [], "coverage": {"by_agent": {}, "by_model": {}},
                "cannot_be_measured": True, "reason": "no run started in this window"}

    monkeypatch.setattr(cj, "build_item_costs", fake_item_costs)
    monkeypatch.setattr(cj, "build_outcome_table", fake_outcome_table)
    return calls


def test_a_window_starting_before_the_retention_cutoff_is_pruned(monkeypatch, kg_root):
    """A window whose start predates run_retention.PRUNE_DAYS reads no run
    directory at all: pruning deletes the whole day directory, so this is not an
    empty result, it is nothing left to read.

    window_days=30, 4 windows: starts at -30, -60, -90, -120 days. PRUNE_DAYS=100,
    so only the 4th window (start -120) is older than the cutoff — the only one
    that must never call into cost_join at all."""
    calls = _stub_cost_join_calls(monkeypatch)
    report = KG.efficiency_report([], set(), entity=ENTITY, now=NOW, num_windows=4)
    windows = KG.successive_windows(NOW, 4)

    assert windows[3] not in calls
    assert calls == windows[:3]

    pruned = report["windows"][3]
    assert pruned["cannot_be_measured"] is True
    assert pruned["reason"] == "run directories pruned"
    assert pruned["headline"] == {}
    assert pruned["table"] == []


def test_the_prune_guard_is_load_bearing(monkeypatch, kg_root):
    """Proof the assertion above is not vacuous: disabling `_pruned_reason`
    (reproducing the guard's removal without touching the file on disk) makes
    the same 120-day-old window call straight into `cost_join` — exactly what
    the guard above exists to prevent."""
    monkeypatch.setattr(KG, "_pruned_reason", lambda *a, **k: None)
    calls = _stub_cost_join_calls(monkeypatch)
    KG.efficiency_report([], set(), entity=ENTITY, now=NOW, num_windows=4)
    windows = KG.successive_windows(NOW, 4)
    assert windows[3] in calls


def test_a_window_still_inside_the_retention_band_is_measured(kg_root):
    """The companion case: a window whose start is within PRUNE_DAYS is read for
    real, even when nothing was ever run in it (an empty root) — this is what
    distinguishes "pruned" from the ordinary "no run started" reason the next
    test covers."""
    report = KG.efficiency_report([_item("issue_A")], set(), entity=ENTITY, now=NOW,
                                  num_windows=1)
    [window] = report["windows"]
    assert window["cannot_be_measured"] is True
    assert window["reason"] != "run directories pruned"
    assert window["reason"] == "no run started in this window"


# --- the headline: cost per fixed item, counted once per item -----------------


def test_an_item_two_agents_worked_is_counted_once_in_the_headline(kg_root):
    """A coder run and a reviewer run both land on issue_A, fixed. Summing
    `build_outcome_table`'s own per-row `fixed_items` would count it twice (once
    under `coder`, once under `reviewer`); the headline must not."""
    _mk_run(kg_root, "2026-10-20", "run-coder", agent="coder", issue="issue_A", usd=2.0)
    _mk_run(kg_root, "2026-10-21", "run-reviewer", agent="reviewer", issue="issue_A", usd=3.0)
    items = [_item("issue_A", state="fixed")]

    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    end = datetime(2026, 10, 31, tzinfo=timezone.utc)
    item_costs = cj.build_item_costs(start, end, items)
    headline = KG._lane_fixed_item_totals(item_costs)

    lane = headline["subscription_credit"]
    assert lane["fixed_items"] == 1
    assert lane["usd"] == 5.0
    assert lane["cost_per_fixed_item"] == 5.0


def test_a_lane_with_no_fixed_item_reports_no_cost_per_fixed_item(kg_root):
    """An item still open has spend but is not fixed: the lane's spend is real,
    the cost-per-fixed-item figure is None (never a false $0 or a divide by
    zero)."""
    _mk_run(kg_root, "2026-10-20", "run-a", issue="issue_A", usd=4.0)
    items = [_item("issue_A", state="open")]
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    end = datetime(2026, 10, 31, tzinfo=timezone.utc)
    headline = KG._lane_fixed_item_totals(cj.build_item_costs(start, end, items))
    lane = headline["subscription_credit"]
    assert lane["usd"] == 4.0
    assert lane["fixed_items"] == 0
    assert lane["cost_per_fixed_item"] is None


def test_an_unpriced_model_leaves_the_lane_unmeasured_not_zero(kg_root):
    _mk_run(kg_root, "2026-10-20", "run-a", issue="issue_A", usd=0.0, unpriced=True,
           model="mystery/model-x")
    items = [_item("issue_A", state="fixed")]
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    end = datetime(2026, 10, 31, tzinfo=timezone.utc)
    headline = KG._lane_fixed_item_totals(cj.build_item_costs(start, end, items))
    lane = headline["subscription_credit"]
    assert lane["usd"] is None
    assert lane["unpriced_models"] == ["mystery/model-x"]
    assert lane["cost_per_fixed_item"] is None


# --- coverage shares ------------------------------------------------------------


def test_share_of_runs_with_a_work_item_and_share_not_yet_finished(kg_root):
    _mk_run(kg_root, "2026-10-20", "run-fixed", issue="issue_A", usd=1.0)
    _mk_run(kg_root, "2026-10-20", "run-open", issue="issue_B", usd=1.0)
    _mk_run(kg_root, "2026-10-20", "run-loose", issue=None, usd=1.0)  # no item, no PR
    items = [_item("issue_A", state="fixed"), _item("issue_B", state="open")]

    report = KG.efficiency_report(items, set(), entity=ENTITY,
                                  now=datetime(2026, 11, 19, tzinfo=timezone.utc),
                                  num_windows=1)
    [window] = report["windows"]
    # 2 of 3 runs carried a work item.
    assert window["share_runs_with_work_item"] == pytest.approx(2 / 3)
    # Of the 2 attributed items, 1 (issue_B) is not yet finished.
    assert window["share_attributed_items_not_finished"] == pytest.approx(1 / 2)


# --- entity scoping (platform/decisions/0099 item 10) --------------------------


def test_entity_filter_keeps_only_matching_rows_and_drops_the_unregistered_one(
        kg_root, monkeypatch, tmp_path):
    """Two synthetic entities' own runs and items, plus a run whose repo is not
    in the registry at all. The `alpha-ent` reading must hold only alpha's own
    figures — never beta's spend, even though beta's crew and entity are both
    real and registered — and must count the unregistered run as dropped,
    distinct from how beta's row is simply excluded."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "<root>/alpha-widget", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "<root>/beta-widget", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    _mk_run(kg_root, "2026-10-20", "run-alpha", repo="alpha-repo", issue="issue_alpha", usd=2.0)
    _mk_run(kg_root, "2026-10-20", "run-beta", repo="beta-repo", issue="issue_beta", usd=5.0)
    _mk_run(kg_root, "2026-10-20", "run-ghost", repo="ghost-repo", usd=9.0)  # unregistered crew
    items = [_item("issue_alpha", product="alpha-widget", state="fixed"),
            _item("issue_beta", product="beta-widget", state="fixed")]

    report = KG.efficiency_report(items, set(), entity="alpha-ent", now=NOW, num_windows=1)
    [window] = report["windows"]

    assert report["entity"] == "alpha-ent"
    lane = window["headline"]["subscription_credit"]
    assert lane["usd"] == 2.0  # alpha's own $2, never beta's $5
    assert lane["fixed_items"] == 1
    [row] = window["table"]
    assert row["lanes"]["subscription_credit"]["runs"] == 1
    assert row["lanes"]["subscription_credit"]["usd"] == 2.0
    assert window["dropped_runs"] == 1  # run-ghost, unregistered crew
    assert window["dropped_items"] == 0  # issue_beta names a real, just different, entity


def _item_entity_scenario(monkeypatch, tmp_path, kg_root):
    """Two synthetic entities' own registered products, plus `ghost-widget`,
    which names no registered crew at all. Every run's `repo` resolves to
    `alpha-ent` so `dropped_runs`/the run-side filter stay fixed at 0 —
    only the item-side filter (`_split_items_by_entity`) decides what each
    assertion below sees. Returns the built `items` list for the caller to
    report against."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "<root>/alpha-widget", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "<root>/beta-widget", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    _mk_run(kg_root, "2026-10-20", "run-alpha", repo="alpha-repo", issue="issue_alpha", usd=2.0)
    _mk_run(kg_root, "2026-10-20", "run-beta", repo="alpha-repo", issue="issue_beta", usd=5.0)
    _mk_run(kg_root, "2026-10-20", "run-ghost", repo="alpha-repo", issue="issue_ghost", usd=9.0)
    return [_item("issue_alpha", product="alpha-widget", state="fixed"),
           _item("issue_beta", product="beta-widget", state="fixed"),
           _item("issue_ghost", product="ghost-widget", state="fixed")]


def test_item_entity_filter_keeps_only_matching_items_and_drops_the_unregistered_one(
        kg_root, monkeypatch, tmp_path):
    """Items of two synthetic, registered entities plus an item whose product
    (`ghost-widget`) names no registered crew at all — every run is attributed
    to the same `alpha-ent` repo, so this isolates the item-side filter from
    the run-side one `test_entity_filter_keeps_only_matching_rows_and_drops_
    the_unregistered_one` already covers. The `alpha-ent` reading must hold
    only alpha's own item's cost — never beta's, which names a real, just
    different, entity — and must count the unregistered item as dropped."""
    items = _item_entity_scenario(monkeypatch, tmp_path, kg_root)

    report = KG.efficiency_report(items, set(), entity="alpha-ent", now=NOW, num_windows=1)
    [window] = report["windows"]

    lane = window["headline"]["subscription_credit"]
    assert lane["usd"] == 2.0  # alpha's own $2 only, never beta's $5 or ghost's $9
    assert lane["fixed_items"] == 1
    assert window["dropped_runs"] == 0  # every run's own repo names alpha-ent
    assert window["dropped_items"] == 1  # issue_ghost, unregistered product


def test_the_item_entity_filter_is_load_bearing(kg_root, monkeypatch, tmp_path):
    """Proof the assertions above are not vacuous: disabling
    `_split_items_by_entity` (reproducing the item-side filter's removal
    without touching the file on disk) folds beta's and the unregistered
    ghost item's own cost into the `alpha-ent` reading, and reports no item
    dropped at all — exactly what the filter above exists to prevent."""
    items = _item_entity_scenario(monkeypatch, tmp_path, kg_root)
    monkeypatch.setattr(KG, "_split_items_by_entity",
                        lambda items, entity, registry_document: (items, set()))

    report = KG.efficiency_report(items, set(), entity="alpha-ent", now=NOW, num_windows=1)
    [window] = report["windows"]

    lane = window["headline"]["subscription_credit"]
    assert lane["usd"] == 16.0  # alpha's $2 + beta's $5 + ghost's $9, wrongly merged
    assert window["dropped_items"] == 0


# --- baseline: the earliest MEASURABLE window, not the most recent ------------


def _window(cannot_be_measured):
    return {"start": "s", "end": "e", "cannot_be_measured": cannot_be_measured,
            "reason": None, "headline": {}, "table": [], "coverage": None,
            "share_runs_with_work_item": None, "share_attributed_items_not_finished": None}


def test_the_earliest_measurable_window_is_marked_baseline(monkeypatch):
    """windows[] is newest-first; the measurable ones are indices 1 and 2 (older
    than index 0, which has no coverage). The baseline must land on index 2, the
    chronologically earliest with coverage — not on index 0 or 1."""
    calls = [_window(True), _window(False), _window(False)]

    def fake_window(start, end, now, items, queue_ids, entity, registry_document):
        return calls.pop(0)

    monkeypatch.setattr(KG, "_efficiency_window", fake_window)
    report = KG.efficiency_report([], set(), entity=ENTITY, now=NOW, num_windows=3)
    flags = [w["baseline"] for w in report["windows"]]
    assert flags == [False, False, True]


def test_no_baseline_when_every_window_is_unmeasurable(monkeypatch):
    monkeypatch.setattr(KG, "_efficiency_window", lambda *a, **k: _window(True))
    report = KG.efficiency_report([], set(), entity=ENTITY, now=NOW, num_windows=2)
    assert all(not w["baseline"] for w in report["windows"])


# --- Goal 4: wip (E3·4) ---------------------------------------------------------


def test_wip_cannot_be_measured_when_the_lease_list_is_empty():
    """The plan's own done-when test: an empty lease list reads cannot-be-
    measured, naming when (trivially, now) the history it found begins —
    never a report that looks complete with a zero-everywhere series."""
    report = KG.wip_report([], [], entity=ENTITY, now=NOW)
    assert report["cannot_be_measured"] is True
    assert report["reason"] == f"lease history begins {NOW.isoformat()}"
    assert report["by_product"] == {}
    assert report["dropped_leases"] == 0
    assert report["excluded_leases"] == 0


def test_a_lease_whose_root_item_cannot_be_found_is_dropped():
    items = [_item("issue_alpha")]
    leases = [_lease("issue_ghost", taken_at="2026-10-01T00:00:00Z")]
    now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    assert report["dropped_leases"] == 1
    assert report["excluded_leases"] == 0
    assert report["cannot_be_measured"] is True
    assert report["by_product"] == {}


def test_a_written_lease_is_excluded_rather_than_counted_as_dropped():
    """ADR-0076: a one-write hold taken and released in the same second was
    never really "held" in the sense this goal measures — it is EXCLUDED,
    not DROPPED (`dropped_leases` is for a row this reading cannot resolve
    to an entity at all, which a written lease's own root item resolves
    just fine)."""
    items = [_item("issue_root")]
    leases = [_lease("issue_root", taken_at="2026-10-01T00:00:00Z",
                     release_reason="written", released_at="2026-10-01T00:00:00Z")]
    now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    assert report["excluded_leases"] == 1
    assert report["dropped_leases"] == 0
    assert report["cannot_be_measured"] is True  # nothing else survives the exclusion
    assert report["by_product"] == {}


def test_the_written_lease_exclusion_is_load_bearing(monkeypatch):
    """Proof the assertion above is not vacuous: disabling `_is_written_lease`
    (reproducing the exclusion's removal without touching the file on disk)
    folds the written lease's own root straight into the series — exactly
    what the exclusion above exists to prevent."""
    items = [_item("issue_root")]
    leases = [_lease("issue_root", taken_at="2026-10-01T00:00:00Z",
                     release_reason="written", released_at="2026-10-01T00:00:01Z")]
    now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(KG, "_is_written_lease", lambda lease: False)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    assert report["cannot_be_measured"] is False
    assert report["excluded_leases"] == 0
    assert report["by_product"]["widget"]["daily"][0]["max"] == 1


def test_a_dead_lease_with_no_release_ends_at_its_last_heartbeat():
    """A dead lease expired unseen rather than being released: it must end at
    its own `heartbeat_at`, never at `expires_at` (set here to a much later,
    deliberately wrong value) and never at `now` (the lease is long dead by
    the time this reading runs)."""
    items = [_item("issue_root")]
    leases = [_lease("issue_root", taken_at="2026-10-01T00:00:00Z", dead=True,
                     heartbeat_at="2026-10-01T02:00:00Z",
                     expires_at="2026-10-01T10:00:00Z")]
    now = datetime(2026, 10, 1, 5, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    [day] = report["by_product"]["widget"]["daily"]
    # Held hours 00:00 and 01:00 only (end exclusive at the 02:00 heartbeat);
    # 02:00 through 05:00 read as not held — 2 of the 6 sampled hours.
    assert day["mean"] == pytest.approx(2 / 6)
    assert day["max"] == 1


def test_the_dead_lease_heartbeat_end_is_load_bearing(monkeypatch):
    """Proof the assertion above is not vacuous: a `_lease_interval` that
    (wrongly) treats every lease as held through `now`, dead or not,
    reports this lease held for the WHOLE window instead of just its first
    two hours — exactly what ending a dead lease at its heartbeat exists to
    prevent."""
    items = [_item("issue_root")]
    leases = [_lease("issue_root", taken_at="2026-10-01T00:00:00Z", dead=True,
                     heartbeat_at="2026-10-01T02:00:00Z",
                     expires_at="2026-10-01T10:00:00Z")]
    now = datetime(2026, 10, 1, 5, 0, tzinfo=timezone.utc)

    def wrongly_always_live(lease, now):
        start = cj.parse_iso(lease["taken_at"])
        return start, now + timedelta(microseconds=1)

    monkeypatch.setattr(KG, "_lease_interval", wrongly_always_live)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    [day] = report["by_product"]["widget"]["daily"]
    assert day["mean"] == 1.0


def test_two_leases_sharing_a_root_count_that_root_once():
    """An epic lease and an item lease nested under it (two leases, one
    `root_id`) must count as ONE root item held, never two."""
    items = [_item("issue_root")]
    leases = [
        _lease("issue_root", taken_at="2026-10-01T00:00:00Z", run_id="run-a"),
        _lease("issue_root", taken_at="2026-10-01T00:30:00Z", run_id="run-b"),
    ]
    now = datetime(2026, 10, 1, 1, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    [day] = report["by_product"]["widget"]["daily"]
    assert day["max"] == 1


def test_two_different_roots_held_at_once_count_as_two():
    items = [_item("issue_root_a"), _item("issue_root_b")]
    leases = [_lease("issue_root_a", taken_at="2026-10-01T00:00:00Z"),
             _lease("issue_root_b", taken_at="2026-10-01T00:00:00Z")]
    now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    [day] = report["by_product"]["widget"]["daily"]
    assert day["max"] == 2


def test_deck_ship_date_is_marked_with_before_after_means_against_both_dates(monkeypatch):
    """Both dates are marked on the series and each gives its own before/after
    mean. Monkeypatched to round hours so the expected means can be hand-
    checked rather than depending on the real dates' odd minute/second."""
    ship = datetime(2026, 8, 28, 0, 0, tzinfo=timezone.utc)
    alt = datetime(2026, 8, 28, 5, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(KG, "DECK_SHIP_DATE", ship)
    monkeypatch.setattr(KG, "DECK_SHIP_DATE_ALTERNATIVE", alt)

    items = [_item("issue_root")]
    leases = [
        # Held 22:00..00:00 (2 hours), before the ship date, then released.
        _lease("issue_root", taken_at="2026-08-27T22:00:00Z", run_id="run-a",
              release_reason="idle", released_at="2026-08-28T00:00:00Z"),
        # Taken back up at 03:00 and still live at `now` (06:00) — covers
        # the sample landing exactly on `now`, the off-by-one this goal's
        # own `_lease_interval` exists to get right.
        _lease("issue_root", taken_at="2026-08-28T03:00:00Z", run_id="run-b"),
    ]
    now = datetime(2026, 8, 28, 6, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)

    assert report["deck_ship_date"] == ship.isoformat()
    assert report["deck_ship_date_alternative"] == alt.isoformat()
    p = report["by_product"]["widget"]
    # Before ship (22:00, 23:00): held both hours.
    assert p["mean_before_deck_ship"] == 1.0
    assert p["reason_before_deck_ship"] is None
    # After ship (00:00..06:00, 7 hours): held only 03:00..06:00 (4 of 7),
    # including the 06:00 sample landing exactly on `now`.
    assert p["mean_after_deck_ship"] == pytest.approx(4 / 7)
    # Before alt (22:00..04:00, 7 hours): held 22:00,23:00,03:00,04:00 (4 of 7).
    assert p["mean_before_deck_ship_alternative"] == pytest.approx(4 / 7)
    # After alt (05:00, 06:00): held both hours.
    assert p["mean_after_deck_ship_alternative"] == 1.0
    assert p["reason_before_deck_ship_alternative"] is None


def test_a_products_pre_deck_baseline_cannot_be_measured_when_its_own_history_starts_after(
        monkeypatch):
    """A product whose own earliest surviving lease starts ON the Deck ship
    date (never before it) still gets a series — only its `mean_before_
    deck_ship` reads `None`, paired with a reason naming when its own
    history begins, rather than a false 0."""
    ship = datetime(2026, 8, 28, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(KG, "DECK_SHIP_DATE", ship)
    items = [_item("issue_root")]
    leases = [_lease("issue_root", taken_at="2026-08-28T00:00:00Z")]
    now = datetime(2026, 8, 28, 2, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity=ENTITY, now=now)
    p = report["by_product"]["widget"]
    assert p["mean_before_deck_ship"] is None
    assert p["reason_before_deck_ship"] == f"lease history begins {ship.isoformat()}"
    assert p["mean_after_deck_ship"] == 1.0


def test_wip_entity_filter_keeps_only_matching_products_and_drops_the_unregistered_root(
        monkeypatch, tmp_path):
    """Two synthetic entities' own registered products, plus a lease whose
    root item names no registered crew at all. The `alpha-ent` reading must
    hold only alpha's own product — never beta's, which names a real, just
    different, entity — and must count the unregistered root as dropped."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "<root>/alpha-widget", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "<root>/beta-widget", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    items = [_item("issue_alpha", product="alpha-widget"),
            _item("issue_beta", product="beta-widget")]
    leases = [_lease("issue_alpha", taken_at="2026-10-01T00:00:00Z"),
             _lease("issue_beta", taken_at="2026-10-01T00:00:00Z"),
             _lease("issue_ghost", taken_at="2026-10-01T00:00:00Z")]  # no item at all
    now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity="alpha-ent", now=now)
    assert set(report["by_product"]) == {"alpha-widget"}
    assert report["dropped_leases"] == 1  # issue_ghost's root item cannot be found


def test_the_wip_entity_filter_is_load_bearing(monkeypatch, tmp_path):
    """Proof the assertion above is not vacuous: disabling `_entity_for_product`
    (reproducing the entity filter's removal without touching the file on
    disk) folds beta's own product straight into the `alpha-ent` reading —
    exactly what the filter above exists to prevent."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "<root>/alpha-widget", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "<root>/beta-widget", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    items = [_item("issue_alpha", product="alpha-widget"),
            _item("issue_beta", product="beta-widget")]
    leases = [_lease("issue_alpha", taken_at="2026-10-01T00:00:00Z"),
             _lease("issue_beta", taken_at="2026-10-01T00:00:00Z")]
    now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity="alpha-ent", now=now)
    assert set(report["by_product"]) == {"alpha-widget"}

    monkeypatch.setattr(KG, "_entity_for_product", lambda product, registry_document: "alpha-ent")
    wrong_report = KG.wip_report(leases, items, entity="alpha-ent", now=now)
    assert set(wrong_report["by_product"]) == {"alpha-widget", "beta-widget"}


def test_wip_excluded_and_dropped_counts_leave_out_another_entitys_leases(
        monkeypatch, tmp_path):
    """A `written` lease and a regular lease, both rooted in `beta-ent`'s own
    product, must not swell `alpha-ent`'s `excluded_leases` or `dropped_leases`
    — each resolves fine, just to a different, valid entity, so it is out of
    scope rather than excluded or dropped. Resolving entity before checking
    `written` is what keeps this true; checking `written` first (as a trial
    run against the live Library found on 2026-11-15, printing "excluded
    (written): 4612 lease(s)" for `--entity convivy`) counts every entity's
    written leases into each other entity's own reading."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "<root>/alpha-widget", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "<root>/beta-widget", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    items = [_item("issue_beta_written", product="beta-widget"),
            _item("issue_beta_regular", product="beta-widget")]
    leases = [
        _lease("issue_beta_written", taken_at="2026-10-01T00:00:00Z",
              release_reason="written", released_at="2026-10-01T00:00:00Z"),
        _lease("issue_beta_regular", taken_at="2026-10-01T00:00:00Z"),
    ]
    now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    report = KG.wip_report(leases, items, entity="alpha-ent", now=now)
    assert report["excluded_leases"] == 0
    assert report["dropped_leases"] == 0
    assert report["by_product"] == {}
    assert report["cannot_be_measured"] is True


# --- Goal 1: churn and collisions (E3·1) ---------------------------------------


def test_churn_cannot_be_measured_when_refusals_is_none():
    """`refusals=None` is `issue_client.list_lease_refusals`'s own
    unreachable-Library case — this must read as cannot-be-measured, never
    as an empty (all-zero) series."""
    report = KG.churn_report(None, [], entity=ENTITY, now=NOW)
    assert report["cannot_be_measured"] is True
    assert report["reason"] == "cannot read lease refusals from the Library"
    assert report["weekly"] == []
    assert report["series_start"] is None


def test_churn_cannot_be_measured_when_no_refusal_resolves_to_the_entity():
    report = KG.churn_report([], [], entity=ENTITY, now=NOW)
    assert report["cannot_be_measured"] is True
    assert report["reason"] == "no lease refusal recorded for this entity"
    assert report["dropped_refusals"] == 0


def test_churn_weekly_bucketing_and_label_rate_on_fixed_fixtures(monkeypatch, tmp_path):
    """Three refusals across two ISO weeks (2026-W33, 2026-W34), broken down
    by product and by blocks_by; four items, one filed before the series
    started (excluded from every cohort) and the rest split across two
    filing-month cohorts with known duplicate counts."""
    _write_registry(monkeypatch, tmp_path, {
        "widget": {
            "class": "project", "display": "Widget", "owner": "test-owner",
            "home_dir": "<root>/widget", "dirs": [], "crew": "widget",
            "lifecycle": "active", "products": [], "repos": ["widget"],
            "aliases": [], "kb": "local", "entity": ENTITY,
        },
        "widget-a": {
            "class": "project", "display": "Widget A", "owner": "test-owner",
            "home_dir": "<root>/widget-a", "dirs": [], "crew": "widget-a",
            "lifecycle": "active", "products": [], "repos": ["widget-a"],
            "aliases": [], "kb": "local", "entity": ENTITY,
        },
        "widget-b": {
            "class": "project", "display": "Widget B", "owner": "test-owner",
            "home_dir": "<root>/widget-b", "dirs": [], "crew": "widget-b",
            "lifecycle": "active", "products": [], "repos": ["widget-b"],
            "aliases": [], "kb": "local", "entity": ENTITY,
        },
    })
    refusals = [
        _refusal("refusal_1", at="2026-08-10T12:00:00Z", product="widget-a",
                blocks_by="crew-a"),
        _refusal("refusal_2", at="2026-08-11T09:00:00Z", product="widget-b",
                blocks_by="crew-b"),
        _refusal("refusal_3", at="2026-08-18T09:00:00Z", product="widget-a",
                blocks_by="crew-a"),
    ]
    items = [
        _item("issue_before", state="duplicate", created_at="2026-07-01T00:00:00Z"),
        _item("issue_aug_dup", state="duplicate", created_at="2026-08-15T00:00:00Z"),
        _item("issue_aug_open", state="open", created_at="2026-08-20T00:00:00Z"),
        _item("issue_sep_dup", state="duplicate", created_at="2026-09-05T00:00:00Z"),
    ]
    report = KG.churn_report(refusals, items, entity=ENTITY, now=NOW)

    assert report["cannot_be_measured"] is False
    assert report["series_start"] == "2026-08-10T12:00:00+00:00"

    weekly = {w["week"]: w for w in report["weekly"]}
    assert set(weekly) == {"2026-W33", "2026-W34"}
    w33 = weekly["2026-W33"]
    assert w33["count"] == 2
    assert w33["by_product"] == {"widget-a": 1, "widget-b": 1}
    assert w33["by_blocks_by"] == {"crew-a": 1, "crew-b": 1}
    w34 = weekly["2026-W34"]
    assert w34["count"] == 1
    assert w34["by_product"] == {"widget-a": 1}
    assert w34["by_blocks_by"] == {"crew-a": 1}

    # issue_before is filed before the series started (2026-08-10) and must
    # not appear in any cohort at all.
    label = report["label_rate_by_month"]
    assert set(label) == {"2026-08", "2026-09"}
    assert label["2026-08"] == {"total": 2, "duplicates": 1, "rate": 0.5}
    assert label["2026-09"] == {"total": 1, "duplicates": 1, "rate": 1.0}

    assert report["label_rate_baseline"]["duplicates"] == 18
    assert report["label_rate_baseline"]["total"] == 580
    assert report["label_rate_baseline"]["is_floor"] is True
    assert report["semantic_rate"] == (
        "cannot be measured: semantic reading not yet taken by the Library")


def test_churn_an_item_filed_before_the_series_start_is_excluded_from_every_cohort():
    """Proof the cohort window above is not vacuous: an item filed before
    the first recorded refusal must never contribute to any month's own
    total, duplicate or otherwise."""
    refusals = [_refusal("refusal_1", at="2026-08-10T00:00:00Z")]
    items = [_item("issue_before", state="duplicate", created_at="2026-07-01T00:00:00Z")]
    report = KG.churn_report(refusals, items, entity=ENTITY, now=NOW)
    assert report["label_rate_by_month"] == {}


def test_churn_entity_filter_keeps_only_matching_rows_and_drops_the_unregistered_one(
        monkeypatch, tmp_path):
    """Refusals and items of two synthetic entities, plus a refusal whose
    product names no registered crew at all. The `alpha-ent` reading must
    hold only alpha's own refusal — never beta's, which names a real, just
    different, entity — and must count the unregistered one as dropped."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "<root>/alpha-widget", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "<root>/beta-widget", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    refusals = [
        _refusal("refusal_alpha", at="2026-08-10T00:00:00Z", product="alpha-widget",
                blocks_by="alpha-crew"),
        _refusal("refusal_beta", at="2026-08-10T00:00:00Z", product="beta-widget",
                blocks_by="beta-crew"),
        _refusal("refusal_ghost", at="2026-08-10T00:00:00Z", product="ghost-widget",
                blocks_by="ghost-crew"),
    ]
    items = [_item("issue_alpha", product="alpha-widget", state="fixed",
                   created_at="2026-08-12T00:00:00Z"),
            _item("issue_beta", product="beta-widget", state="duplicate",
                  created_at="2026-08-12T00:00:00Z")]
    report = KG.churn_report(refusals, items, entity="alpha-ent", now=NOW)

    assert report["cannot_be_measured"] is False
    assert report["dropped_refusals"] == 1  # refusal_ghost, unregistered crew
    assert report["dropped_items"] == 0  # issue_beta names a real, just different, entity
    [week] = report["weekly"]
    assert week["count"] == 1  # alpha's own refusal only, never beta's or ghost's
    assert week["by_product"] == {"alpha-widget": 1}
    assert week["by_blocks_by"] == {"alpha-crew": 1}
    # alpha's own item only (issue_beta, a real different entity, is excluded
    # from this reading entirely, not counted as dropped).
    assert report["label_rate_by_month"]["2026-08"] == {
        "total": 1, "duplicates": 0, "rate": 0.0}


def test_the_churn_entity_filter_is_load_bearing(monkeypatch, tmp_path):
    """Proof the assertions above are not vacuous: disabling
    `_entity_for_product` (reproducing the entity filter's removal without
    touching the file on disk) folds beta's own refusal straight into the
    `alpha-ent` reading."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "<root>/alpha-widget", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "<root>/beta-widget", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    refusals = [
        _refusal("refusal_alpha", at="2026-08-10T00:00:00Z", product="alpha-widget"),
        _refusal("refusal_beta", at="2026-08-10T00:00:00Z", product="beta-widget"),
    ]
    report = KG.churn_report(refusals, [], entity="alpha-ent", now=NOW)
    assert report["weekly"][0]["count"] == 1

    monkeypatch.setattr(KG, "_entity_for_product", lambda product, registry_document: "alpha-ent")
    wrong_report = KG.churn_report(refusals, [], entity="alpha-ent", now=NOW)
    assert wrong_report["weekly"][0]["count"] == 2


# --- CLI: bin/keel-goals -------------------------------------------------------


def test_fetch_queue_ids_returns_the_ids_the_library_lists(keel_goals_cli, monkeypatch):
    monkeypatch.setattr(IC, "list_corrections_queues",
                        lambda *a, **k: [{"id": "cq_A"}, {"id": "cq_B"}])
    assert keel_goals_cli.fetch_queue_ids() == {"cq_A", "cq_B"}


def test_fetch_queue_ids_is_none_when_the_lookup_fails(keel_goals_cli, monkeypatch):
    def unreachable(*a, **k):
        raise IC.IssueQueueUnavailable("connection refused")

    monkeypatch.setattr(IC, "list_corrections_queues", unreachable)
    assert keel_goals_cli.fetch_queue_ids() is None


def test_efficiency_reads_every_item_through_list_all_items(
        keel_goals_cli, monkeypatch, capsys, tmp_path):
    """The plan calls for `issue_client.list_all_items` specifically (it already
    dedups across every state), never a hand-rolled per-state loop."""
    monkeypatch.setattr(cj, "RUNS_ROOT", tmp_path / "agent-runs")
    (tmp_path / "agent-runs").mkdir()
    calls = []
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: calls.append(1) or [])
    monkeypatch.setattr(IC, "list_corrections_queues", lambda *a, **k: [])

    def must_not_be_called(*a, **k):
        raise AssertionError("keel-goals must read list_all_items, not a per-state loop")

    monkeypatch.setattr(IC, "list_issues_by_state", must_not_be_called)
    assert keel_goals_cli.main(["efficiency", "--entity", ENTITY]) == 0
    assert calls == [1]


def test_an_unreachable_library_exits_1_with_no_report(keel_goals_cli, monkeypatch, capsys):
    def unreachable(*a, **k):
        raise IC.IssueQueueUnavailable("connection refused")

    monkeypatch.setattr(IC, "list_all_items", unreachable)
    assert keel_goals_cli.main(["efficiency", "--entity", ENTITY]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no report written" in captured.err


def test_the_except_clause_is_scoped_to_the_librarys_own_failure(keel_goals_cli, monkeypatch):
    """The CLI's `except IC.IssueQueueUnavailable` is specific, not a blind
    `except Exception`: a different failure still propagates rather than being
    swallowed into the same clean exit 1."""
    def wrong_exception(*a, **k):
        raise RuntimeError("some other failure")

    monkeypatch.setattr(IC, "list_all_items", wrong_exception)
    with pytest.raises(RuntimeError):
        keel_goals_cli.main(["efficiency", "--entity", ENTITY])


def test_an_invalid_entity_is_refused_with_no_report(keel_goals_cli, capsys):
    """Mirrors `crew_registration`'s own refusal: an `--entity` the install
    does not declare is refused before the Library is ever read."""
    assert keel_goals_cli.main(["efficiency", "--entity", "not-a-real-entity"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no report written" in captured.err


def test_an_empty_run_root_prints_cannot_be_measured(keel_goals_cli, monkeypatch, capsys, tmp_path):
    """E3·2's explicit done-when test: an empty run root reports cannot-be-measured
    rather than a report that looks complete with zero figures."""
    monkeypatch.setattr(cj, "RUNS_ROOT", tmp_path / "agent-runs")
    (tmp_path / "agent-runs").mkdir()
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [_item("issue_A")])
    monkeypatch.setattr(IC, "list_corrections_queues", lambda *a, **k: [])
    assert keel_goals_cli.main(["efficiency", "--entity", ENTITY]) == 0
    out = capsys.readouterr().out
    assert "cannot be measured" in out


def test_the_windows_flag_controls_how_many_windows_are_built(
        keel_goals_cli, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cj, "RUNS_ROOT", tmp_path / "agent-runs")
    (tmp_path / "agent-runs").mkdir()
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(IC, "list_corrections_queues", lambda *a, **k: [])
    assert keel_goals_cli.main(
        ["efficiency", "--entity", ENTITY, "--windows", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["windows"]) == 2


def test_the_json_flag_prints_the_full_report_structure(
        keel_goals_cli, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cj, "RUNS_ROOT", tmp_path / "agent-runs")
    (tmp_path / "agent-runs").mkdir()
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(IC, "list_corrections_queues", lambda *a, **k: [])
    assert keel_goals_cli.main(
        ["efficiency", "--entity", ENTITY, "--json", "--windows", "1"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["goal"] == "efficiency"
    assert payload["window_days"] == 30
    assert payload["entity"] == ENTITY
    [window] = payload["windows"]
    assert window["cannot_be_measured"] is True


def test_a_control_character_in_an_unpriced_model_name_cannot_forge_the_report(
        keel_goals_cli, monkeypatch, capsys, tmp_path):
    """A model name comes from whoever's run wrote meta.json, not an allowlist —
    the same untrusted field `bin/work-item-cost` already sanitizes. The run is
    dated relative to the real clock (the CLI's own `main` calls
    `datetime.now()`, unlike the lib-level tests above), so it lands inside the
    single default window regardless of when this test runs."""
    runs = tmp_path / "agent-runs"
    runs.mkdir()
    recent = datetime.now(timezone.utc) - timedelta(days=5)
    _mk_run(runs, recent.date().isoformat(), "run-a", issue="issue_A", usd=0.0, unpriced=True,
           model="evil\x1b[2Jmodel",
           started=recent.isoformat().replace("+00:00", "Z"))
    monkeypatch.setattr(cj, "RUNS_ROOT", runs)
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [_item("issue_A", state="fixed")])
    monkeypatch.setattr(IC, "list_corrections_queues", lambda *a, **k: [])
    assert keel_goals_cli.main(["efficiency", "--entity", ENTITY, "--windows", "1"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "evil [2Jmodel" in out


# --- CLI: bin/keel-goals wip ----------------------------------------------------


def test_wip_reads_leases_through_list_leases_state_all(keel_goals_cli, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(IC, "list_leases", lambda state="all", **k: calls.append(state) or [])
    assert keel_goals_cli.main(["wip", "--entity", ENTITY]) == 0
    assert calls == ["all"]


def test_wip_an_unreachable_library_for_leases_exits_1_with_no_report(
        keel_goals_cli, monkeypatch, capsys):
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])

    def unreachable(*a, **k):
        raise IC.IssueQueueUnavailable("connection refused")

    monkeypatch.setattr(IC, "list_leases", unreachable)
    assert keel_goals_cli.main(["wip", "--entity", ENTITY]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no report written" in captured.err


def test_wip_an_invalid_entity_is_refused_with_no_report(keel_goals_cli, capsys):
    assert keel_goals_cli.main(["wip", "--entity", "not-a-real-entity"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no report written" in captured.err


def test_wip_prints_cannot_be_measured_when_the_lease_list_is_empty(
        keel_goals_cli, monkeypatch, capsys):
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(IC, "list_leases", lambda *a, **k: [])
    assert keel_goals_cli.main(["wip", "--entity", ENTITY]) == 0
    out = capsys.readouterr().out
    assert "cannot be measured" in out


def test_wip_json_flag_prints_the_full_report_structure(keel_goals_cli, monkeypatch, capsys):
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(IC, "list_leases", lambda *a, **k: [])
    assert keel_goals_cli.main(["wip", "--entity", ENTITY, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["goal"] == "wip"
    assert payload["entity"] == ENTITY
    assert payload["cannot_be_measured"] is True


# --- CLI: bin/keel-goals churn ---------------------------------------------------


def test_churn_reads_refusals_through_list_lease_refusals(keel_goals_cli, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(IC, "list_lease_refusals", lambda **k: calls.append(1) or [])
    assert keel_goals_cli.main(["churn", "--entity", ENTITY]) == 0
    assert calls == [1]


def test_churn_an_unreachable_lease_refusals_reports_cannot_be_measured_not_zero(
        keel_goals_cli, monkeypatch, capsys):
    """The plan's own done-when test: an unreachable `/lease-refusals` must
    read as cannot-be-measured, never as a report that looks complete with
    a false 0 refusals this week."""
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])

    def unreachable(*a, **k):
        raise IC.IssueQueueUnavailable("connection refused")

    monkeypatch.setattr(IC, "list_lease_refusals", unreachable)
    assert keel_goals_cli.main(["churn", "--entity", ENTITY]) == 0
    out = capsys.readouterr().out
    assert "cannot be measured" in out
    assert "Series start" not in out


def test_churn_an_unreachable_items_queue_exits_1_with_no_report(
        keel_goals_cli, monkeypatch, capsys):
    """Unlike the refusals source just above, an unreachable item queue is
    the same failure every subcommand already refuses to report through —
    `main` reads it before dispatching to any goal."""
    def unreachable(*a, **k):
        raise IC.IssueQueueUnavailable("connection refused")

    monkeypatch.setattr(IC, "list_all_items", unreachable)
    assert keel_goals_cli.main(["churn", "--entity", ENTITY]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no report written" in captured.err


def test_churn_an_invalid_entity_is_refused_with_no_report(keel_goals_cli, capsys):
    assert keel_goals_cli.main(["churn", "--entity", "not-a-real-entity"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no report written" in captured.err


def test_churn_json_flag_prints_the_full_report_structure(keel_goals_cli, monkeypatch, capsys):
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(IC, "list_lease_refusals", lambda **k: [])
    assert keel_goals_cli.main(["churn", "--entity", ENTITY, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["goal"] == "churn"
    assert payload["entity"] == ENTITY
    assert payload["cannot_be_measured"] is True


# --- Goal 3: transparency (E3·3) -------------------------------------------------


def _run_view_row(run_id, *, repo="widget", holds=None):
    """A synthetic `/runs` row, shaped per `platform/contracts/library-
    protocol` §3.7."""
    return {"run_id": run_id, "agent": "coder", "task": "", "started_at": "t",
            "repo": repo, "worktree": "", "pid": 1, "parent_run": None, "holds": holds}


def _runs_view(rows, *, available=True, reason=None):
    return {"runs": rows, "available": available, "reason": reason,
            "generated_at": "t", "stale_after_seconds": 2}


def _session_view_row(session, *, crew="widget", progressing=True,
                      working_on_text=None, working_on_stale=False):
    """A synthetic `/sessions` row, shaped per `platform/contracts/library-
    protocol` §3.7."""
    return {"session": session, "crew": crew, "state": "working", "alive": True,
            "progressing": progressing, "last_event_age": 1, "ctx_pct": 10,
            "agent_run_count": 0,
            "working_on": {"text": working_on_text, "age": None, "since": None,
                          "stale": working_on_stale}}


def _sessions_view(rows, *, available=True, reason=None):
    return {"sessions": rows, "available": available, "reason": reason, "generated_at": "t"}


def _run_sample(run_id, *, repo="widget", working=None, held_root_id=None):
    """A synthetic run ground-truth sample, shaped per `bin/keel-goals`'
    own `sample_runs`."""
    return {"run_id": run_id, "repo": repo, "working": working, "held_root_id": held_root_id}


def _session_sample(session, *, cwd, progressing=True, working_on_text=None,
                    working_on_stale=False):
    """A synthetic session ground-truth sample, shaped per `bin/keel-goals`'
    own `sample_sessions`."""
    return {"session": session, "cwd": cwd, "progressing": progressing,
            "working_on_text": working_on_text, "working_on_stale": working_on_stale}


@pytest.fixture
def transparency_registry(monkeypatch, tmp_path):
    """Overrides the autouse `_widget_entity_registry`'s `<root>/widget` home
    with an ABSOLUTE one: `_crew_for_cwd` compares a session's own `cwd`
    against each registered unit's resolved `home_dir` by plain string
    match, and a synthetic session's `cwd` here is itself a bare string
    with no real directory backing it, so it must already be the resolved
    (absolute) form `projects.registry_home` would produce."""
    _write_registry(monkeypatch, tmp_path, {
        "widget": {
            "class": "project", "display": "Widget", "owner": "test-owner",
            "home_dir": "/registry/widget", "dirs": [], "crew": "widget",
            "lifecycle": "active", "products": [], "repos": ["widget"],
            "aliases": [], "kb": "local", "entity": ENTITY,
        },
    })


def test_transparency_cannot_be_measured_when_the_runs_view_is_unreachable():
    """The plan's own done-when test: an unreachable view route must read as
    cannot-be-measured, never as a report with an empty or zero-agreement
    sample."""
    report = KG.transparency_report([], [], None, _sessions_view([]), entity=ENTITY, now=NOW)
    assert report["cannot_be_measured"] is True
    assert report["reason"] == "cannot read the crew view from the Library"
    assert report["runs"] == {}
    assert report["sessions"] == {}


def test_transparency_cannot_be_measured_when_the_sessions_view_is_unreachable():
    report = KG.transparency_report([], [], _runs_view([]), None, entity=ENTITY, now=NOW)
    assert report["cannot_be_measured"] is True
    assert report["reason"] == "cannot read the crew view from the Library"


def test_transparency_cannot_be_measured_when_the_runs_view_answers_unavailable():
    report = KG.transparency_report(
        [], [], _runs_view([], available=False, reason="register unreachable"),
        _sessions_view([]), entity=ENTITY, now=NOW)
    assert report["cannot_be_measured"] is True
    assert report["reason"] == "runs view unavailable: register unreachable"


def test_transparency_cannot_be_measured_when_the_sessions_view_answers_unavailable():
    report = KG.transparency_report(
        [], [], _runs_view([]),
        _sessions_view([], available=False, reason="registry unreadable"),
        entity=ENTITY, now=NOW)
    assert report["cannot_be_measured"] is True
    assert report["reason"] == "sessions view unavailable: registry unreadable"


def test_transparency_presence_flags_a_run_missing_from_the_view(transparency_registry):
    run_samples = [_run_sample("run-a"), _run_sample("run-b")]
    runs_view = _runs_view([_run_view_row("run-a")])
    report = KG.transparency_report(
        run_samples, [], runs_view, _sessions_view([]), entity=ENTITY, now=NOW)
    r = report["runs"]
    assert r["presence"] == {"matched": 1, "total": 2, "rate": pytest.approx(0.5)}
    assert r["missing_run_ids"] == ["run-b"]


def test_transparency_no_ghosts_flags_a_dead_run_shown_in_the_view(transparency_registry):
    run_samples = [_run_sample("run-a")]
    runs_view = _runs_view([_run_view_row("run-a"), _run_view_row("run-ghost")])
    report = KG.transparency_report(
        run_samples, [], runs_view, _sessions_view([]), entity=ENTITY, now=NOW)
    r = report["runs"]
    assert r["no_ghosts"] == {"matched": 1, "total": 2, "rate": pytest.approx(0.5)}
    assert r["ghost_run_ids"] == ["run-ghost"]


def test_transparency_runs_state_compares_holds_to_the_live_lease(transparency_registry):
    run_samples = [_run_sample("run-a", held_root_id="issue_A"),
                  _run_sample("run-b", held_root_id=None)]
    runs_view = _runs_view([_run_view_row("run-a", holds="issue_A"),
                            _run_view_row("run-b", holds="issue_WRONG")])
    report = KG.transparency_report(
        run_samples, [], runs_view, _sessions_view([]), entity=ENTITY, now=NOW)
    assert report["runs"]["state"] == {"matched": 1, "total": 2, "rate": pytest.approx(0.5)}


def test_transparency_working_and_idle_are_counted_but_never_scored(transparency_registry):
    """`tool_calls.jsonl` activity has no matching field on a `/runs` row to
    compare it against — it is reported for context, never folded into a
    pass/fail rate."""
    run_samples = [_run_sample("run-a", working=True), _run_sample("run-b", working=False),
                  _run_sample("run-c", working=None)]
    runs_view = _runs_view([_run_view_row("run-a"), _run_view_row("run-b"),
                            _run_view_row("run-c")])
    report = KG.transparency_report(
        run_samples, [], runs_view, _sessions_view([]), entity=ENTITY, now=NOW)
    assert report["runs"]["working"] == 1
    assert report["runs"]["idle"] == 1


def test_transparency_sessions_state_compares_progressing(transparency_registry):
    cwd = "/registry/widget"
    session_samples = [_session_sample("co-a", cwd=cwd, progressing=True),
                       _session_sample("co-b", cwd=cwd, progressing=False)]
    sessions_view = _sessions_view([_session_view_row("co-a", progressing=True),
                                    _session_view_row("co-b", progressing=True)])
    report = KG.transparency_report(
        [], session_samples, _runs_view([]), sessions_view, entity=ENTITY, now=NOW)
    assert report["sessions"]["state"] == {"matched": 1, "total": 2, "rate": pytest.approx(0.5)}


def test_transparency_freshness_flags_a_stale_line_the_view_calls_fresh(transparency_registry):
    cwd = "/registry/widget"
    session_samples = [_session_sample("co-a", cwd=cwd, working_on_text="doing X",
                                       working_on_stale=True)]
    sessions_view = _sessions_view(
        [_session_view_row("co-a", working_on_text="doing X", working_on_stale=False)])
    report = KG.transparency_report(
        [], session_samples, _runs_view([]), sessions_view, entity=ENTITY, now=NOW)
    assert report["sessions"]["freshness"] == {"matched": 0, "total": 1, "rate": 0.0}


def test_transparency_freshness_skips_a_session_with_no_working_on_line(transparency_registry):
    """A session with no `working_on` line at all has nothing for this
    check to call stale or fresh — it must not be scored a false match or
    mismatch either way."""
    cwd = "/registry/widget"
    session_samples = [_session_sample("co-a", cwd=cwd, working_on_text=None,
                                       working_on_stale=False)]
    sessions_view = _sessions_view(
        [_session_view_row("co-a", working_on_text=None, working_on_stale=True)])
    report = KG.transparency_report(
        [], session_samples, _runs_view([]), sessions_view, entity=ENTITY, now=NOW)
    assert report["sessions"]["freshness"] == {"matched": 0, "total": 0, "rate": None}


def test_transparency_overall_pools_runs_and_sessions_presence(transparency_registry):
    cwd = "/registry/widget"
    run_samples = [_run_sample("run-a"), _run_sample("run-b")]
    session_samples = [_session_sample("co-a", cwd=cwd)]
    runs_view = _runs_view([_run_view_row("run-a")])  # run-b missing
    sessions_view = _sessions_view([_session_view_row("co-a")])  # present
    report = KG.transparency_report(
        run_samples, session_samples, runs_view, sessions_view, entity=ENTITY, now=NOW)
    # 2 of 3 live entities (run-a, co-a) appear in the view; run-b does not.
    assert report["overall"]["presence"] == {"matched": 2, "total": 3, "rate": pytest.approx(2 / 3)}


def test_transparency_entity_filter_keeps_only_matching_rows_and_drops_the_unregistered_one(
        monkeypatch, tmp_path):
    """Two synthetic entities' own run and session rows, plus a run whose
    `repo` and a session whose `cwd` each name no registered crew at all.
    The `alpha-ent` reading must hold only alpha's own rows — never beta's,
    which name a real, just different, entity — and must count each
    unregistered row as dropped, on BOTH the ground-truth and view sides,
    for BOTH runs and sessions."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "/registry/alpha", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "/registry/beta", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    run_samples = [_run_sample("run-alpha", repo="alpha-repo"),
                  _run_sample("run-beta", repo="beta-repo"),
                  _run_sample("run-ghost", repo="ghost-repo")]
    session_samples = [_session_sample("co-alpha", cwd="/registry/alpha/s"),
                       _session_sample("co-beta", cwd="/registry/beta/s"),
                       _session_sample("co-ghost", cwd="/unregistered/x")]
    runs_view = _runs_view([_run_view_row("run-alpha", repo="alpha-repo"),
                            _run_view_row("run-beta", repo="beta-repo"),
                            _run_view_row("run-view-ghost", repo="ghost-repo")])
    sessions_view = _sessions_view([_session_view_row("co-alpha", crew="alpha-widget"),
                                    _session_view_row("co-beta", crew="beta-widget"),
                                    _session_view_row("co-view-ghost", crew="ghost-widget")])

    report = KG.transparency_report(
        run_samples, session_samples, runs_view, sessions_view, entity="alpha-ent", now=NOW)

    assert report["entity"] == "alpha-ent"
    assert report["dropped_runs"] == 1  # run-ghost, unregistered repo
    assert report["dropped_sessions"] == 1  # co-ghost, unregistered cwd
    assert report["dropped_view_runs"] == 1  # run-view-ghost, unregistered repo
    assert report["dropped_view_sessions"] == 1  # co-view-ghost, unregistered crew
    assert report["runs"]["live_count"] == 1
    assert report["runs"]["view_count"] == 1
    assert report["sessions"]["live_count"] == 1
    assert report["sessions"]["view_count"] == 1


def test_the_transparency_entity_filter_is_load_bearing(monkeypatch, tmp_path):
    """Proof the assertions above are not vacuous: disabling
    `_entity_for_session_cwd` (reproducing the session-side filter's removal
    without touching the file on disk) folds beta's own session straight
    into the `alpha-ent` reading."""
    _write_registry(monkeypatch, tmp_path, {
        "alpha-widget": {
            "class": "project", "display": "Alpha Widget", "owner": "test-owner",
            "home_dir": "/registry/alpha", "dirs": [], "crew": "alpha-widget",
            "lifecycle": "active", "products": [], "repos": ["alpha-repo"],
            "aliases": [], "kb": "local", "entity": "alpha-ent",
        },
        "beta-widget": {
            "class": "project", "display": "Beta Widget", "owner": "test-owner",
            "home_dir": "/registry/beta", "dirs": [], "crew": "beta-widget",
            "lifecycle": "active", "products": [], "repos": ["beta-repo"],
            "aliases": [], "kb": "local", "entity": "beta-ent",
        },
    })
    session_samples = [_session_sample("co-alpha", cwd="/registry/alpha/s"),
                       _session_sample("co-beta", cwd="/registry/beta/s")]
    sessions_view = _sessions_view([_session_view_row("co-alpha", crew="alpha-widget"),
                                    _session_view_row("co-beta", crew="beta-widget")])
    report = KG.transparency_report(
        [], session_samples, _runs_view([]), sessions_view, entity="alpha-ent", now=NOW)
    assert report["sessions"]["live_count"] == 1

    monkeypatch.setattr(KG, "_entity_for_session_cwd", lambda cwd, registry_document: "alpha-ent")
    wrong_report = KG.transparency_report(
        [], session_samples, _runs_view([]), sessions_view, entity="alpha-ent", now=NOW)
    assert wrong_report["sessions"]["live_count"] == 2


# --- CLI: bin/keel-goals transparency --------------------------------------------


def test_transparency_does_not_read_the_item_queue(keel_goals_cli, monkeypatch, capsys):
    """Unlike every other subcommand, transparency has no use for a work
    item at all — an unreachable item queue must not stop this reading."""
    def must_not_be_called(*a, **k):
        raise AssertionError("transparency must not read the item queue")

    monkeypatch.setattr(IC, "list_all_items", must_not_be_called)
    monkeypatch.setattr(keel_goals_cli, "sample_runs", lambda now: [])
    monkeypatch.setattr(keel_goals_cli, "sample_sessions", lambda: [])
    monkeypatch.setattr(IC, "get_runs_view",
                        lambda *a, **k: {"runs": [], "available": True, "reason": None})
    monkeypatch.setattr(IC, "get_sessions_view",
                        lambda *a, **k: {"sessions": [], "available": True, "reason": None})
    assert keel_goals_cli.main(["transparency", "--entity", ENTITY]) == 0


def test_transparency_an_unreachable_runs_view_reports_cannot_be_measured(
        keel_goals_cli, monkeypatch, capsys):
    """The plan's own done-when test, at the CLI layer: an unreachable view
    route must read as cannot-be-measured, never as a report with an empty
    or zero-agreement sample."""
    monkeypatch.setattr(IC, "list_all_items", lambda *a, **k: [])
    monkeypatch.setattr(keel_goals_cli, "sample_runs", lambda now: [])
    monkeypatch.setattr(keel_goals_cli, "sample_sessions", lambda: [])

    def unreachable(*a, **k):
        raise IC.IssueQueueUnavailable("connection refused")

    monkeypatch.setattr(IC, "get_runs_view", unreachable)
    monkeypatch.setattr(IC, "get_sessions_view",
                        lambda *a, **k: {"sessions": [], "available": True, "reason": None})
    assert keel_goals_cli.main(["transparency", "--entity", ENTITY]) == 0
    out = capsys.readouterr().out
    assert "cannot be measured" in out


def test_transparency_an_invalid_entity_is_refused_with_no_report(keel_goals_cli, capsys):
    assert keel_goals_cli.main(["transparency", "--entity", "not-a-real-entity"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no report written" in captured.err


def test_transparency_json_flag_prints_the_full_report_structure(
        keel_goals_cli, monkeypatch, capsys):
    monkeypatch.setattr(keel_goals_cli, "sample_runs", lambda now: [])
    monkeypatch.setattr(keel_goals_cli, "sample_sessions", lambda: [])
    monkeypatch.setattr(IC, "get_runs_view",
                        lambda *a, **k: {"runs": [], "available": True, "reason": None})
    monkeypatch.setattr(IC, "get_sessions_view",
                        lambda *a, **k: {"sessions": [], "available": True, "reason": None})
    assert keel_goals_cli.main(["transparency", "--entity", ENTITY, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["goal"] == "transparency"
    assert payload["entity"] == ENTITY
    assert payload["cannot_be_measured"] is False


def test_tool_calls_working_true_within_the_progress_window(
        keel_goals_cli, monkeypatch, tmp_path):
    runs_root = tmp_path / "agent-runs"
    run_dir = runs_root / "2026-11-15" / "run-a"
    run_dir.mkdir(parents=True)
    (run_dir / "tool_calls.jsonl").write_text(
        json.dumps({"timestamp": "2026-11-15T11:59:00Z", "tool_name": "Bash"}) + "\n")
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    now = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
    assert keel_goals_cli._tool_calls_working("run-a", now) is True


def test_tool_calls_working_false_outside_the_progress_window(
        keel_goals_cli, monkeypatch, tmp_path):
    runs_root = tmp_path / "agent-runs"
    run_dir = runs_root / "2026-11-15" / "run-a"
    run_dir.mkdir(parents=True)
    (run_dir / "tool_calls.jsonl").write_text(
        json.dumps({"timestamp": "2026-11-15T00:00:00Z", "tool_name": "Bash"}) + "\n")
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    now = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
    assert keel_goals_cli._tool_calls_working("run-a", now) is False


def test_tool_calls_working_is_none_when_the_run_dir_cannot_be_found(
        keel_goals_cli, monkeypatch, tmp_path):
    monkeypatch.setattr(T, "RUNS_ROOT", tmp_path / "agent-runs")
    (tmp_path / "agent-runs").mkdir()
    assert keel_goals_cli._tool_calls_working("run-missing", NOW) is None


def test_sample_runs_matches_a_live_lease_to_its_own_run_by_run_id(
        keel_goals_cli, monkeypatch, tmp_path):
    monkeypatch.setattr(T, "RUNS_ROOT", tmp_path / "agent-runs")
    (tmp_path / "agent-runs").mkdir()
    monkeypatch.setattr(REG, "list_runs", lambda: [
        {"run_id": "run-a", "agent": "coder", "task": "", "started_at": "t",
         "repo": "widget", "worktree": "", "pid": 1, "parent_run": None}])
    monkeypatch.setattr(
        IC, "list_leases",
        lambda state="all", **k: [{"run_id": "run-a", "root_id": "issue_A"}]
        if state == "live" else [])
    assert keel_goals_cli.sample_runs(NOW) == [
        {"run_id": "run-a", "repo": "widget", "working": None, "held_root_id": "issue_A"}]


def test_sample_runs_leaves_held_root_id_none_when_leases_are_unreachable(
        keel_goals_cli, monkeypatch, tmp_path):
    monkeypatch.setattr(T, "RUNS_ROOT", tmp_path / "agent-runs")
    (tmp_path / "agent-runs").mkdir()
    monkeypatch.setattr(REG, "list_runs", lambda: [
        {"run_id": "run-a", "agent": "coder", "task": "", "started_at": "t",
         "repo": "widget", "worktree": "", "pid": 1, "parent_run": None}])

    def unreachable(*a, **k):
        raise IC.IssueQueueUnavailable("down")

    monkeypatch.setattr(IC, "list_leases", unreachable)
    [sample] = keel_goals_cli.sample_runs(NOW)
    assert sample["held_root_id"] is None


def test_sample_sessions_reads_the_tmux_roster_and_a_fresh_session_state(
        keel_goals_cli, monkeypatch):
    monkeypatch.setattr(SL, "sessions", lambda: {"sessions": [{"name": "co-a", "path": "/x"}]})
    monkeypatch.setattr(SS, "session_state", lambda name, **k: {
        "cwd": "/registry/widget", "progressing": True,
        "working_on": {"text": "doing X", "age": 1, "since": "s", "stale": False}})
    assert keel_goals_cli.sample_sessions() == [
        {"session": "co-a", "cwd": "/registry/widget", "progressing": True,
         "working_on_text": "doing X", "working_on_stale": False}]


def test_sample_sessions_skips_a_session_whose_state_cannot_be_read(keel_goals_cli, monkeypatch):
    monkeypatch.setattr(SL, "sessions", lambda: {"sessions": [{"name": "co-bad", "path": "/x"}]})

    def boom(name, **k):
        raise RuntimeError("no such pane")

    monkeypatch.setattr(SS, "session_state", boom)
    assert keel_goals_cli.sample_sessions() == []
