"""Tests for bin/velocity-report (the engineering-velocity rollup) — the pure
aggregation, derived rates, regexes, and bucketing config."""

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

import projects
from mint_token_lifecycle import RevocationLedger


@contextmanager
def _fake_read_token_env(repo_slug):
    """Stands in for `GA.read_token_env` in a test that drives the real
    `gh_pr_metrics`/`prs_total` and stubs only `_gh_json`: yields a plain
    dict rather than reaching the install's GitHub App."""
    yield {}


def test_derived_rates(velocity_report):
    m = velocity_report
    base = m._blank_metrics()
    base.update(loc_added=1000, loc_removed=300, prs_merged=20, reverts=2,
                ci_runs=10, ci_first_pass=8, scored=5, survived=4)
    d = m.derived(base)
    assert d["loc_net"] == 700
    assert d["change_failure_rate"] == 0.1          # 2/20
    assert d["ci_first_pass_pct"] == 80.0           # 8/10
    assert d["survival_pct"] == 80.0                # 4/5


def test_derived_none_on_zero_denominators(velocity_report):
    d = velocity_report.derived(velocity_report._blank_metrics())
    assert d["loc_net"] == 0
    assert d["change_failure_rate"] is None         # no merges
    assert d["ci_first_pass_pct"] is None
    assert d["survival_pct"] is None


def test_add_sums_ints_and_concats_lists(velocity_report):
    m = velocity_report
    dst, src = m._blank_metrics(), m._blank_metrics()
    dst.update(commits=5, no_local_repos=["a"])
    src.update(commits=3, no_local_repos=["b"])
    m._add(dst, src)
    assert dst["commits"] == 8
    assert dst["no_local_repos"] == ["a", "b"]


def test_feat_and_revert_regexes(velocity_report):
    m = velocity_report
    assert m._FEAT_RE.search("feat: add X")
    assert m._FEAT_RE.search("feat(api)!: change")
    assert m._FEAT_RE.search("[nightly] feat: y")
    assert not m._FEAT_RE.search("fix: a bug")
    # revert is anchored at the subject start (git's `Revert "..."`)
    assert m._REVERT_RE.search('Revert "feat: add X"')
    assert m._REVERT_RE.search("Revert: bad change")
    # the fix: a subject merely mentioning revert is NOT counted
    assert not m._REVERT_RE.search("feat: add a revert button")
    assert not m._REVERT_RE.search("this reverts commit abc")  # body phrase, not a subject
    assert not m._REVERT_RE.search("refactor the parser")


def test_build_alltime_aggregates_per_bucket_and_total(velocity_report, monkeypatch):
    m = velocity_report
    # tiny bucket map so the test is deterministic
    monkeypatch.setattr(m, "BUCKETS", {"A": ["r1", "r2"], "B": ["r3"]})
    monkeypatch.setattr(m, "loc_now", lambda r: {"r1": 100, "r2": 50, "r3": 10}[r])
    monkeypatch.setattr(m, "commits_total", lambda r: {"r1": 5, "r2": 3, "r3": 1}[r])
    monkeypatch.setattr(m, "prs_total", lambda r: {"r1": 4, "r2": 0, "r3": 2}[r])
    monkeypatch.setattr(m, "repo_path", lambda r: __import__("pathlib").Path("/nope") / r)

    at = m.build_alltime()
    a = at["buckets"]["A"]
    assert a["loc_now"] == 150 and a["commits_total"] == 8 and a["prs_total"] == 4
    assert [r["repo"] for r in a["repos"]] == ["r1", "r2"]
    assert a["repos"][1]["prs_total"] == 0
    assert a["pr_stale"] is False          # no fetch failed
    assert at["total"] == {"loc_now": 160, "commits_total": 9, "prs_total": 6, "pr_stale": False}


def test_build_alltime_no_local_reads_the_counting_path_not_the_crew_checkout(
        velocity_report, tmp_path, monkeypatch):
    """`no_local` must read whichever path this run actually counts from
    (`counting_path`), not the crew checkout `repo_path` always resolves to —
    a GitHub repo with a real, populated owned mirror and NO crew checkout at
    all must read `no_local: false`, since every other figure in its row
    (`loc_now`, `commits_total`, `prs_total`) came from a real clone
    (reviewer, round 1)."""
    m = velocity_report
    monkeypatch.setattr(m, "BUCKETS", {"Widget": ["widget"]})
    monkeypatch.setattr(m, "loc_now", lambda r: 10)
    monkeypatch.setattr(m, "commits_total", lambda r: 3)
    monkeypatch.setattr(m, "prs_total", lambda r: 2)

    mirror = tmp_path / "mirror.git"
    mirror.mkdir()
    (mirror / "HEAD").write_text("ref: refs/heads/main\n")
    monkeypatch.setattr(m, "counting_path", lambda r: mirror)
    monkeypatch.setattr(m, "repo_path", lambda r: tmp_path / "no-such-crew-checkout")

    at = m.build_alltime()
    row = at["buckets"]["Widget"]["repos"][0]
    assert row["no_local"] is False, (
        "a populated owned mirror with no crew checkout must not read as no_local")


@pytest.mark.rich_registry
def test_bucketing_config_and_gh_owner(velocity_report):
    m = velocity_report
    assert set(m.BUCKETS) == {
        "Finch", "Harbor", "Galley", "Atlas", "Beacon", "Harness Kit",
        "Orient", "General", "Engineering-internal",
        # three physical-architecture projects, one bucket each (ARCH-426 amendment) —
        # Acme Studio is the PRODUCT they build, which is not a velocity bucket
        "Acme Arch Tools", "Cedar Ridge Circle", "Orchard Lane",
        # Zephyr Guest + Zephyr Marketing + Zephyr Properties (2026-10-21/22): the
        # business-area crews registered alongside the three
        # physical-architecture projects under the same <root>/acme/ umbrella,
        # each added with its BUCKETS row and registry entry in one change.
        "Zephyr Guest", "Zephyr Marketing", "Zephyr Properties",
        # The Keel's two halves plus the steward, split apart on 2026-08-17 (the operator).
        # ARCH-426 read the Keel's repos as four projects sharing a co; 2026-08-06
        # merged them into one; this splits them again on a different line. The cut
        # is the WIRE rather than the repo list: the Library serves the vaults, the
        # Bosun dispatches and measures the crews, and each gets a crew so the two
        # can move in parallel instead of queueing behind one co. "Keel" is a scope
        # now — nothing is built at it, so nothing rolls up to it.
        "Library", "Bosun", "Steward", "Deck",
        # signpost (2026-09-05): property instruction pages reached by a QR code
        # at the property. Listed here in the same change as BUCKETS and the
        # config/projects.json entry, which is the point of this assertion — it
        # is the ONE drift check in a registration chain that otherwise spans
        # seven hand-maintained lists across three repos, and it is the reason
        # the velocity side did not become another forgotten copy.
        "Signpost",
        # outfitter (2026-09-06): the crew working the company bead, added with
        # its BUCKETS row and registry entry in one change for the same reason.
        "Outfitter",
        # telemetry (2026-09-16): the internal product crew, registered with its
        # BUCKETS row in one change.
        "Telemetry",
        # cartographer (2026-10-02): the small-business agentic ops product, registered
        # with its BUCKETS row and registry entry in one change.
        "Cartographer",
        # northwind-concierge (2026-10-22): the captive-portal product for hosts'
        # guests, registered with its BUCKETS row and registry entry in one change.
        "Northwind Concierge",
        "Write Better"}
    # every repo appears in exactly one bucket
    flat = [r for repos in m.BUCKETS.values() for r in repos]
    assert len(flat) == len(set(flat))
    # each physical-architecture project reports for itself; "Acme Studio" is no longer a bucket
    assert m.BUCKETS["Acme Arch Tools"] == ["oak-arch-tools"]
    assert m.BUCKETS["Cedar Ridge Circle"] == ["oak-etc"]
    assert m.BUCKETS["Orchard Lane"] == ["oak-park-villa"]
    assert "Acme Studio" not in m.BUCKETS
    # the shared KB slice still has to land somewhere — an ADR under `oak-studio`
    # cannot be attributed to one property, so it counts for the studio-wide project
    assert m.ADR_PROJECT_BUCKET["oak-studio"] == "Acme Arch Tools"
    # oak-arch-tools resolves to the configured github_login; everything else
    # to convivy, except oak-guest and oak-marketing, which resolve to the
    # registry's own `github_owner` (2026-10-21, relayed by the steward)
    # rather than to github_login, since that is a different owner.
    assert m.gh_full("oak-arch-tools") == "operator-login/oak-arch-tools"
    assert m.gh_full("oak-guest") == f"{projects.get('oak-guest')['github_owner']}/oak-guest"
    assert m.gh_full("oak-marketing") == \
        f"{projects.get('oak-marketing')['github_owner']}/oak-marketing"
    assert m.gh_full("finch") == "convivy/finch"


def test_engineering_internal_survives_with_no_repos_as_the_adr_fallback(velocity_report):
    """It is no longer a PR bucket — every repo it held is now named on its own
    project, and the two sunsetted ones left ~/Convivy/ entirely (ARCH-427). It
    exists ONLY so an ADR whose KB project slug maps to no bucket (`shared`,
    `engineering`, `convivy`, `utility`) still lands somewhere. Deleting it would
    drop those ADRs from the report silently, which is why this is asserted rather
    than left for a reader to infer."""
    m = velocity_report
    assert m.BUCKETS["Engineering-internal"] == []
    # the fallback still routes: the company-altitude KB slugs map to no bucket
    for slug in ("shared", "engineering", "convivy", "utility"):
        assert slug not in m.ADR_PROJECT_BUCKET
        assert m.ADR_PROJECT_BUCKET.get(slug, "Engineering-internal") == "Engineering-internal"


def test_the_sunsetted_kit_repos_are_gone_from_every_bucket(velocity_report):
    """ARCH-427 archived them out of the working set, so they must not roll up
    anywhere — a stale entry would keep reporting a repo that is no longer there."""
    gone = {"multitenant-registry", "multi-agent-slack-bot-kit", "agentic-starter-kit"}
    flat = {r for repos in velocity_report.BUCKETS.values() for r in repos}
    assert not (flat & gone), f"sunsetted repos still bucketed: {flat & gone}"


@pytest.mark.rich_registry
def test_repo_path_maps_acme_umbrella_subdir(velocity_report):
    m = velocity_report
    # Acme Studio repos live one level down under the umbrella, not flat under ~/Convivy —
    # the bug that read 0 commits/LOC for them (the operator, 2026-07-01).
    assert m.repo_path("oak-park-villa") == m.CONVIVY / "acme" / "oak-park-villa"
    assert m.repo_path("oak-arch-tools") == m.CONVIVY / "acme" / "oak-arch-tools"
    # a flat repo is unchanged
    assert m.repo_path("finch") == m.CONVIVY / "finch"


def test_repo_path_accepts_an_ordinary_bare_name(velocity_report):
    m = velocity_report
    assert m.repo_path("acme-widgets") == m.CONVIVY / "acme-widgets"


def test_repo_subpaths_derives_from_a_crafted_registry(velocity_report, tmp_path, monkeypatch):
    """`_repo_subpaths()` reads the shape `REPO_SUBPATH` used to hand-maintain —
    a single-repo unit whose `home_dir` resolves outside <root>/<repo-name> —
    straight from a temporary registry with made-up names, so a newly
    registered project with a non-flat home needs no edit to this file."""
    m = velocity_report
    raw = {
        "acme-nested": {
            "class": "project", "display": "Acme Nested", "owner": "convivy",
            "home_dir": "<root>/umbrella/acme-nested", "dirs": [],
            "crew": "acme-nested", "lifecycle": "active", "products": [],
            "repos": ["acme-nested"], "aliases": [], "kb": "local",
        },
        "acme-flat": {
            "class": "project", "display": "Acme Flat", "owner": "convivy",
            "home_dir": "<root>/acme-flat", "dirs": [],
            "crew": "acme-flat", "lifecycle": "active", "products": [],
            "repos": ["acme-flat"], "aliases": [], "kb": "local",
        },
        "acme-multi": {
            "class": "project", "display": "Acme Multi", "owner": "convivy",
            "home_dir": "<root>/acme-multi", "dirs": [],
            "crew": "acme-multi", "lifecycle": "active", "products": [],
            "repos": ["acme-multi-a", "acme-multi-b"], "aliases": [], "kb": "local",
        },
        "_scopes": {}, "_products": {},
    }
    path = tmp_path / "projects.json"
    path.write_text(__import__("json").dumps(raw))
    monkeypatch.setattr(projects, "PROJECTS_JSON", path)
    projects._load_raw.cache_clear()
    try:
        assert m._repo_subpaths() == {"acme-nested": "umbrella/acme-nested"}
    finally:
        projects._load_raw.cache_clear()


def test_gh_owner_reads_github_owner_private_and_single_repo_owner(
        velocity_report, tmp_path, monkeypatch):
    """`GH_OWNER`'s construction, pinned against a crafted registry: a unit's own
    `github_owner` populates a single-repo unit's entry; `github_owner_private`
    takes the operator's local config instead and is skipped when that config
    has no login; a multi-repo unit contributes nothing, matching every call
    site's behaviour before this table existed."""
    m = velocity_report
    raw = {
        "acme-owned": {
            "class": "project", "display": "Acme Owned", "owner": "convivy",
            "home_dir": "<root>/acme-owned", "dirs": [],
            "crew": "acme-owned", "lifecycle": "active", "products": [],
            "repos": ["acme-owned"], "aliases": [], "kb": "local",
            "github_owner": "acme-org",
        },
        "acme-private": {
            "class": "project", "display": "Acme Private", "owner": "convivy",
            "home_dir": "<root>/acme-private", "dirs": [],
            "crew": "acme-private", "lifecycle": "active", "products": [],
            "repos": ["acme-private"], "aliases": [], "kb": "local",
            "github_owner_private": True,
        },
        "acme-multi": {
            "class": "project", "display": "Acme Multi", "owner": "convivy",
            "home_dir": "<root>/acme-multi", "dirs": [],
            "crew": "acme-multi", "lifecycle": "active", "products": [],
            "repos": ["acme-multi-a", "acme-multi-b"], "aliases": [], "kb": "local",
            "github_owner": "acme-multi-org",
        },
        "_scopes": {}, "_products": {},
    }
    path = tmp_path / "projects.json"
    path.write_text(__import__("json").dumps(raw))
    monkeypatch.setattr(projects, "PROJECTS_JSON", path)
    projects._load_raw.cache_clear()
    try:
        got = m._gh_owners()
        assert got["acme-owned"] == "acme-org"
        assert got["acme-private"] == "operator-login"  # tests/conftest.py's fake login
        assert "acme-multi-a" not in got and "acme-multi-b" not in got
    finally:
        projects._load_raw.cache_clear()


def _gh_owner_unit(display, repo, **extra):
    unit = {
        "class": "project", "display": display, "owner": "convivy",
        "home_dir": f"<root>/{repo}", "dirs": [], "crew": repo,
        "lifecycle": "active", "products": [], "repos": [repo],
        "aliases": [], "kb": "local", "github_owner": "acme-org",
    }
    unit.update(extra)
    return unit


def test_gh_owners_excludes_a_unit_marked_private(velocity_report, tmp_path, monkeypatch):
    """`_gh_owners()` skips a `private: true` unit exactly as `velocity_buckets()`
    does — nothing fetches its PR metrics through `gh_full` since its repos
    carry no bucket, but the table must not name it regardless."""
    m = velocity_report
    raw = {
        "acme-reported": _gh_owner_unit("Acme Reported", "acme-reported"),
        "acme-black-box": _gh_owner_unit("Acme Black Box", "acme-black-box", private=True),
        "_scopes": {}, "_products": {},
    }
    path = tmp_path / "projects.json"
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(projects, "PROJECTS_JSON", path)
    projects._load_raw.cache_clear()
    try:
        got = m._gh_owners()
        assert got.get("acme-reported") == "acme-org"
        assert "acme-black-box" not in got
    finally:
        projects._load_raw.cache_clear()


@pytest.mark.parametrize("value", ("black-box", "excluded"))
def test_gh_owners_excludes_a_unit_with_each_reporting_value(
        value, velocity_report, tmp_path, monkeypatch):
    """`_gh_owners()` skips a unit whose `reporting` reads `"black-box"` or
    `"excluded"`, the same exclusion `velocity_buckets()` and
    `kb_project_bucket_map()` apply, with a sibling carrying no `reporting`
    field left unaffected."""
    m = velocity_report
    raw = {
        "acme-reported": _gh_owner_unit("Acme Reported", "acme-reported"),
        "acme-unreported": _gh_owner_unit(
            "Acme Unreported", "acme-unreported", reporting=value),
        "_scopes": {}, "_products": {},
    }
    path = tmp_path / "projects.json"
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(projects, "PROJECTS_JSON", path)
    projects._load_raw.cache_clear()
    try:
        got = m._gh_owners()
        assert got.get("acme-reported") == "acme-org"
        assert "acme-unreported" not in got
    finally:
        projects._load_raw.cache_clear()


@pytest.mark.rich_registry
def test_adr_project_routing_matches_explanations_buckets(velocity_report):
    # an ADR's project decides its bucket (a harbor ADR counts for Harbor)
    m = velocity_report
    assert m.ADR_PROJECT_BUCKET["harbor"] == "Harbor"
    assert m.ADR_PROJECT_BUCKET["atlas"] == "Atlas"
    assert "shared" not in m.ADR_PROJECT_BUCKET  # falls through to Engineering-internal


def test_every_adr_bucket_is_a_live_bucket(velocity_report):
    """An ADR_PROJECT_BUCKET VALUE has to be a real BUCKETS key, or its ADRs count
    zero in the per-bucket breakdown while the grand total stays right — a wrong
    number that reads as a real one.

    This is not hypothetical: the 2026-08-06 Keel fold renamed three buckets and
    left this map pointing at the old display names, and nothing failed."""
    m = velocity_report
    stale = {slug: b for slug, b in m.ADR_PROJECT_BUCKET.items() if b not in m.BUCKETS}
    assert not stale, f"ADR_PROJECT_BUCKET routes to buckets that no longer exist: {stale}"


def test_the_arch_log_is_attributed_to_a_live_bucket(velocity_report, monkeypatch):
    """`substrate/decisions.md` counts for whichever bucket owns the substrate repo.

    The attribution compares a bucket name against a literal, so a bucket rename
    silently drops every ARCH entry from the per-bucket `arch` field while the
    grand total stays correct — the same failure shape as the test above, and the
    bug that shipped in this PR's first head.

    Asserted through BEHAVIOUR rather than through the source text: stub
    `arch_entries` to a known count, build a window over two buckets, and check the
    number lands on the substrate-owning one and nowhere else. The earlier version
    of this test read `build_window`'s source and looked for the literal — which
    passes today and would either break on a harmless refactor or wave through a
    real regression, depending on which way the text moved (reviewer, round 2)."""
    from datetime import datetime, timezone
    m = velocity_report
    owning = [b for b, repos in m.BUCKETS.items() if "substrate" in repos]
    assert len(owning) == 1, f"substrate must sit in exactly one bucket, found {owning}"
    arch_bucket = owning[0]

    monkeypatch.setattr(m, "BUCKETS", {arch_bucket: ["substrate"], "Other": ["widget"]})
    _stub_window_deps(m, monkeypatch)
    monkeypatch.setattr(m, "arch_entries", lambda s, u=None: 42)
    monkeypatch.setattr(m, "gh_pr_metrics", lambda r, s, u=None: {})

    out = m.build_window(30, datetime(2026, 6, 30, tzinfo=timezone.utc))
    assert out["buckets"][arch_bucket]["arch"] == 42, (
        f"the ARCH log did not land on {arch_bucket!r}, the bucket that owns substrate")
    assert out["buckets"]["Other"]["arch"] == 0, "the ARCH log leaked into another bucket"
    assert out["total"]["arch"] == 42


# --- transient-failure hardening (the operator 2026-06-30): never let a failed GitHub fetch
# masquerade as no-GitHub / a false 0; carry the last-known-good value forward -------


@pytest.mark.parametrize("repo", [
    "../../etc",
    "acme/../../etc",
    "/etc/passwd",
])
def test_repo_path_refuses_a_repo_string_shaped_like_a_path(velocity_report, repo):
    """`repos` is a registry field a crew-register write can put anything into
    (crew_registration.build_row() only requires a non-empty string) — a value
    with '/' or '..', or an absolute path, must never reach the `git -C`
    read-only join against CONVIVY (security-reviewer, PR #987)."""
    with pytest.raises(ValueError):
        velocity_report.repo_path(repo)


def test_gh_pr_metrics_raises_on_fetch_error_else_returns_the_counts(velocity_report, monkeypatch):
    m = velocity_report
    monkeypatch.setattr(m.GA, "read_token_env", _fake_read_token_env)
    monkeypatch.setattr(m, "_gh_json", lambda *a, **k: None)             # retries exhausted
    with pytest.raises(m.FetchError):
        m.gh_pr_metrics("widget", "2026-06-01")
    monkeypatch.setattr(m, "_gh_json",
                        lambda *a, **k: [{"title": "feat: x"}, {"title": "fix: y"}])
    assert m.gh_pr_metrics("widget", "2026-06-01") == {"prs_merged": 2, "features": 1}


# --- the GitHub credential seam (company/decisions/0027): every `gh` call
# runs on a token minted from the install's own GitHub App, never the
# operator's `gh` login ------------------------------------------------------

def test_gh_pr_metrics_threads_the_minted_tokens_env_into_the_gh_call(
        velocity_report, monkeypatch):
    """Drives the real `GA.read_token_env` (only `GA.installed_app` and
    `GA.mint_token` are stubbed — `GA.gh_env` runs for real): the minted
    token lands in `GH_TOKEN`, and `GH_CONFIG_DIR` is an empty, throwaway
    directory, on the `gh pr list` call `gh_pr_metrics` makes.

    The stubbed `mint_token` revokes its token the instant the `with` block
    that yielded it exits; `fake_run` asserts the token it was handed is
    still live, catching a `gh` call that ran after that block had already
    closed (PR #1254's `publish_scan` shape)."""
    from pathlib import Path

    m = velocity_report
    monkeypatch.setattr(
        m.GA, "installed_app",
        lambda: m.GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))

    ledger = RevocationLedger()

    def _check(repo_slug, verb):
        assert repo_slug == "convivy/widget"
        assert verb == "read"

    monkeypatch.setattr(m.GA, "mint_token",
                        ledger.mint_token_stub(token="ghs_minted_token", check=_check))

    captured = []

    def fake_run(argv, **kwargs):
        env = kwargs.get("env")
        assert env["GH_TOKEN"] == "ghs_minted_token"
        ledger.assert_live(env["GH_TOKEN"])
        config_dir = Path(env["GH_CONFIG_DIR"])
        assert config_dir.is_dir()
        assert list(config_dir.iterdir()) == []
        captured.append(env)
        return type("P", (), {"returncode": 0, "stdout": "[]", "stderr": ""})()

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    assert m.gh_pr_metrics("widget", "2026-06-01") == {"prs_merged": 0, "features": 0}
    assert captured, "gh must have been called with the minted token's environment"


def test_gh_pr_metrics_a_mint_failure_runs_no_gh_process(velocity_report, monkeypatch):
    """A repo whose token cannot be minted never runs `gh`, and the failure
    takes the same `FetchError` path a failed `gh pr list` already takes —
    carried forward by the caller rather than written as a false 0 — but
    naming the mint's reason rather than 'after retries'."""
    m = velocity_report

    class _FailingReadTokenEnv:
        def __init__(self, repo_slug):
            pass

        def __enter__(self):
            raise m.GA.Unreadable("no App key configured at .../app.pem")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(m.GA, "read_token_env", _FailingReadTokenEnv)
    calls = []
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: calls.append((a, k)))

    with pytest.raises(m.FetchError, match="cannot mint a GitHub token"):
        m.gh_pr_metrics("widget", "2026-06-01")
    assert calls == [], "a mint failure must never fall back to running gh"


def test_ensure_mirror_clones_on_first_use_then_fetches_on_later_calls(
        velocity_report, tmp_path, monkeypatch):
    """`ensure_mirror` on a GitHub repo runs `agentctl git -R <owner/repo>`
    (the install's own GitHub App token, minted and applied inside that
    subprocess) — stubbed here the way every other velocity-report test
    stubs a `subprocess.run` call, never a real network reach. First use
    (no mirror on disk yet): a `--mirror` clone, run from the mirror's own
    PARENT, since the destination does not exist yet. Every call after: a
    plain `fetch`, run from INSIDE the mirror itself — `agentctl git -R`
    takes no `-C` of its own (bin/agent-platform-autopull's
    `fetch_shipwright`), hence `cwd` rather than `-C` either way."""
    m = velocity_report
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(m, "mirror_path", lambda r: mirrors / f"{r}.git")
    monkeypatch.setattr(m, "gh_full", lambda r: "convivy/widget")

    calls: list = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs.get("cwd")))
        if "clone" in argv:
            dest = Path(argv[-1])
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "HEAD").write_text("ref: refs/heads/main\n")
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(m.subprocess, "run", fake_run)

    m.ensure_mirror("widget")
    argv1, cwd1 = calls[0]
    assert argv1 == [str(m.AGENTCTL), "git", "-R", "convivy/widget", "clone",
                     "--mirror", "--quiet", "git@github.com:convivy/widget.git",
                     str(mirrors / "widget.git")]
    assert cwd1 == str(mirrors)

    m.ensure_mirror("widget")
    argv2, cwd2 = calls[1]
    assert argv2 == [str(m.AGENTCTL), "git", "-R", "convivy/widget", "fetch", "--quiet"]
    assert cwd2 == str(mirrors / "widget.git")


def test_ensure_mirror_resolves_the_slug_from_the_registry_never_the_crew_checkouts_origin(
        velocity_report, tmp_path, monkeypatch):
    """The slug `ensure_mirror` mints for comes from the registry's own
    `gh_full`/`GH_OWNER` table, never a parse of the CREW checkout's `origin`
    remote. A crew's own sessions can rewrite that remote, and the install's
    GitHub App can read every repository in the org, so a rewritten remote
    must never pick which repository gets cloned into the mirrors directory
    (security reviewer, round 1). The crew checkout here is a REAL clone
    whose `origin` names a DIFFERENT owner/repo than the registry, so a test
    that still passed with the origin's answer would prove the vulnerability
    this guards against."""
    import subprocess
    m = velocity_report
    mirrors = tmp_path / "mirrors"
    crew = tmp_path / "crew"
    crew.mkdir()
    subprocess.run(["git", "-C", str(crew), "init", "-q"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(crew), "remote", "add", "origin",
                    "https://github.com/rewritten-owner/unrelated-repo.git"],
                   capture_output=True, check=True)
    monkeypatch.setattr(m, "mirror_path", lambda r: mirrors / f"{r}.git")
    monkeypatch.setattr(m, "repo_path", lambda r: crew)
    monkeypatch.setattr(m, "gh_full", lambda r: "registry-owner/widget")

    captured: list = []

    def fake_run(argv, **kwargs):
        captured.append(list(argv))
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    m.ensure_mirror("widget")

    assert captured[0][3] == "registry-owner/widget", (
        "the minted slug must come from the registry, never the crew "
        "checkout's rewritable origin remote")


def test_ensure_mirror_raises_and_cleans_up_a_failed_clone(
        velocity_report, tmp_path, monkeypatch):
    """A failed clone's half-written destination is removed, naming why in
    the raised `MirrorError` — otherwise the NEXT run's `(mp / 'HEAD').
    exists()` check would misread a HEAD-less half-clone as already
    mirrored, or git would refuse to clone again into a destination that
    exists and is non-empty but incomplete (git-clone(1))."""
    m = velocity_report
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(m, "mirror_path", lambda r: mirrors / f"{r}.git")
    monkeypatch.setattr(m, "gh_full", lambda r: "convivy/widget")

    def fake_run(argv, **kwargs):
        dest = Path(argv[-1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "config").write_text("half-written\n")   # no HEAD: an incomplete clone
        return type("P", (), {"returncode": 128, "stdout": "", "stderr": "fatal: boom"})()

    monkeypatch.setattr(m.subprocess, "run", fake_run)

    with pytest.raises(m.MirrorError, match=r"clone of convivy/widget.*boom"):
        m.ensure_mirror("widget")
    assert not (mirrors / "widget.git").exists(), (
        "a failed clone's half-written destination must not survive, or the "
        "next run would see a HEAD-less directory and refuse to clone again")


def test_ensure_mirror_cleans_up_a_clone_that_raised_instead_of_exiting_nonzero(
        velocity_report, tmp_path, monkeypatch):
    """A clone that raises (`TimeoutExpired`, a `subprocess.SubprocessError`
    subclass) after creating its destination must leave no partial mirror
    behind, exactly like the nonzero-exit path above — otherwise the next
    run's `(mp / 'HEAD').exists()` check misreads the half-written directory
    as already mirrored, or git refuses to clone again into it (shadow
    reviewer, round 1 suggestion)."""
    m = velocity_report
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(m, "mirror_path", lambda r: mirrors / f"{r}.git")
    monkeypatch.setattr(m, "gh_full", lambda r: "convivy/widget")

    def fake_run(argv, **kwargs):
        dest = Path(argv[-1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "config").write_text("half-written\n")   # no HEAD: an incomplete clone
        raise m.subprocess.TimeoutExpired(cmd=argv, timeout=300)

    monkeypatch.setattr(m.subprocess, "run", fake_run)

    with pytest.raises(m.MirrorError, match=r"clone of convivy/widget.*failed to run"):
        m.ensure_mirror("widget")
    assert not (mirrors / "widget.git").exists(), (
        "a clone that raised after creating its destination must not leave "
        "a partial mirror behind")


def test_ensure_mirror_raises_on_a_failed_fetch_without_touching_the_mirror(
        velocity_report, tmp_path, monkeypatch):
    """A failed `fetch` (the mirror already exists) names why, and leaves the
    existing mirror exactly as it was — there is nothing to clean up, unlike
    a failed first clone."""
    m = velocity_report
    mp = tmp_path / "mirrors" / "widget.git"
    mp.mkdir(parents=True)
    (mp / "HEAD").write_text("ref: refs/heads/main\n")
    monkeypatch.setattr(m, "mirror_path", lambda r: mp)
    monkeypatch.setattr(m, "gh_full", lambda r: "convivy/widget")

    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: type(
        "P", (), {"returncode": 1, "stdout": "", "stderr": "fatal: unreachable"})())

    with pytest.raises(m.MirrorError, match=r"fetch of convivy/widget.*unreachable"):
        m.ensure_mirror("widget")
    assert (mp / "HEAD").exists(), "an existing mirror must survive a failed fetch"


def test_git_fetch_delegates_every_repo_to_ensure_mirror_never_the_crew_checkout(
        velocity_report, monkeypatch):
    """`git_fetch` calls `ensure_mirror` and nothing else — in particular it
    never calls `_git` (the crew checkout's own fetch), the exact write
    issue_01M8KSK3ZGYVXJR0ZKKNF90D8C forbids against a crew's working
    checkout."""
    m = velocity_report
    calls: list = []
    monkeypatch.setattr(m, "ensure_mirror", lambda r: calls.append(r))

    def _must_not_touch_crew_checkout(*a, **k):
        raise AssertionError(
            "git_fetch must never read/write the crew checkout")
    monkeypatch.setattr(m, "_git", _must_not_touch_crew_checkout)

    assert m.git_fetch("widget") is None
    assert calls == ["widget"]


def test_git_fetch_returns_the_mirror_errors_reason(velocity_report, monkeypatch):
    """A `MirrorError` from `ensure_mirror` becomes `git_fetch`'s return
    value — the string `main()` records into `degraded.mirror_errors`,
    rather than an exception that would abort the whole `--fetch` pass over
    every other bucket repo."""
    m = velocity_report

    def boom(r):
        raise m.MirrorError("clone of convivy/widget's mirror failed: boom")
    monkeypatch.setattr(m, "ensure_mirror", boom)

    assert m.git_fetch("widget") == "clone of convivy/widget's mirror failed: boom"


def _stub_window_deps(m, monkeypatch):
    # deps take an optional until bound (as-of history) — accept and ignore it.
    monkeypatch.setattr(m, "git_metrics", lambda r, s, u=None: {
        "has_local": True, "commits": 5, "loc_added": 0, "loc_removed": 0, "reverts": 0})
    monkeypatch.setattr(m, "scorecard_quality", lambda s, u=None: {})
    monkeypatch.setattr(m, "adrs_minted", lambda s, u=None: {})
    monkeypatch.setattr(m, "arch_entries", lambda s, u=None: 0)


def test_build_window_carries_forward_prs_on_fetch_error(velocity_report, monkeypatch):
    from datetime import datetime, timezone
    m = velocity_report
    monkeypatch.setattr(m, "BUCKETS", {"Widget": ["widget"]})
    _stub_window_deps(m, monkeypatch)

    def boom(r, s, u=None):
        raise m.FetchError("gh down")
    monkeypatch.setattr(m, "gh_pr_metrics", boom)
    now = datetime(2026, 6, 30, tzinfo=timezone.utc)

    prev = {"windows": {"30": {"buckets": {"Widget": {"prs_merged": 243, "features": 10}}}}}
    v = m.build_window(30, now, prev)["buckets"]["Widget"]
    assert v["prs_merged"] == 243 and v["features"] == 10   # last-known-good, NOT a false 0
    assert v["pr_stale"] is True
    assert m.build_window(30, now, prev)  # (sanity: no crash)
    # total is flagged stale so the dashboard can show the number is held
    assert m.build_window(30, now, prev)["total"]["pr_stale"] is True
    # with no prior snapshot it can't fabricate — stays 0 but is still flagged stale,
    # so the page shows "—/stale", never a confident 0.
    v0 = m.build_window(30, now, {})["buckets"]["Widget"]
    assert v0["prs_merged"] == 0 and v0["pr_stale"] is True


def test_build_alltime_carries_forward_prs_total_on_fetch_error(velocity_report, monkeypatch):
    import pathlib
    m = velocity_report
    monkeypatch.setattr(m, "BUCKETS", {"Widget": ["widget"]})
    monkeypatch.setattr(m, "loc_now", lambda r: 100)
    monkeypatch.setattr(m, "commits_total", lambda r: 5)
    monkeypatch.setattr(m, "repo_path", lambda r: pathlib.Path("/nope") / r)

    def boom(r):
        raise m.FetchError("gh down")
    monkeypatch.setattr(m, "prs_total", boom)

    prev = {"alltime": {"buckets": {"Widget": {"repos": [{"repo": "widget", "prs_total": 600}]}}}}
    at = m.build_alltime(prev)
    row = at["buckets"]["Widget"]["repos"][0]
    assert row["prs_total"] == 600         # carried forward, not flipped to 0
    assert row["pr_stale"] is True
    # staleness propagates to the bucket + grand total (symmetric with build_window)
    assert at["buckets"]["Widget"]["pr_stale"] is True and at["total"]["pr_stale"] is True


# --- velocity index (weighted 0–100) ----------------------------------------

def test_norm_rate_anchors_on_frozen_baseline(velocity_report):
    m = velocity_report
    assert m._norm_rate(10, 10) == 50.0     # at baseline → 50
    assert m._norm_rate(20, 10) == 100.0    # 2× baseline → 100
    assert m._norm_rate(40, 10) == 100.0    # capped, never above 100
    assert m._norm_rate(0, 10) == 0.0       # real baseline, fell to 0 → genuine stall → 0
    # no frozen baseline: activity reads a neutral 50; no basis at all → None (drops out)
    assert m._norm_rate(5, 0) == 50.0
    assert m._norm_rate(0, 0) is None


def test_velocity_index_weights_and_renormalizes_over_present(velocity_report):
    m = velocity_report
    # 7-day window; baseline 10 merged/wk and 2 feat/wk → this window sits exactly at
    # baseline on both rate components (→ 50 each).
    base = {"prs_merged": 10.0, "features": 2.0}
    full = {"prs_merged": 10, "features": 2, "survival_pct": 80.0,
            "ci_first_pass_pct": 90.0, "change_failure_rate": 0.1}
    r = m.velocity_index(full, 7, base)
    # 50·.35 + 80·.25 + 90·.20 + 50·.10 + 90·.10 = 69.5
    assert r["score"] == 69.5
    assert set(r["components"]) == {"throughput", "survival", "ci_first_pass",
                                    "features", "stability"}
    assert r["components"]["stability"]["value"] == 90.0   # (1 − 0.1)·100

    # drop survival (no scored runs) → its .25 weight renormalizes across the rest.
    partial = {**full, "survival_pct": None}
    r2 = m.velocity_index(partial, 7, base)
    # (50·.35 + 90·.20 + 50·.10 + 90·.10) / .75 = 49.5/.75 = 66.0
    assert r2["score"] == 66.0
    assert "survival" not in r2["components"]
    assert round(sum(c["weight"] for c in r2["components"].values()), 3) == 1.0


def test_velocity_index_none_when_no_basis(velocity_report):
    m = velocity_report
    # no baseline, no activity, no quality rows → no basis to score (a freshly
    # added bucket), so the index is None (page shows "—"), not a misleading 0.
    r = m.velocity_index({"prs_merged": 0, "features": 0}, 30, {})
    assert r["score"] is None and r["components"] == {}
    # but a real baseline that fell to zero IS a genuine stall → scores 0, not None.
    r2 = m.velocity_index({"prs_merged": 0, "features": 0}, 30,
                          {"prs_merged": 5.0, "features": 1.0})
    assert r2["score"] == 0.0
    assert set(r2["components"]) == {"throughput", "features"}


def test_attach_index_writes_score_into_buckets_and_total(velocity_report):
    m = velocity_report
    windows = {"7": {
        "buckets": {"Widget": {"prs_merged": 20, "features": 4, "survival_pct": 100.0,
                             "ci_first_pass_pct": 100.0, "change_failure_rate": 0.0}},
        "total": {"prs_merged": 20, "features": 4, "survival_pct": 100.0,
                  "ci_first_pass_pct": 100.0, "change_failure_rate": 0.0},
    }}
    baseline = {"per_week": {"Widget": {"prs_merged": 10.0, "features": 2.0},
                             "TOTAL": {"prs_merged": 10.0, "features": 2.0}}}
    m.attach_index(windows, baseline)
    # every component maxed (2× baseline throughput/features, 100% quality) → 100.
    assert windows["7"]["buckets"]["Widget"]["velocity_index"]["score"] == 100.0
    assert windows["7"]["total"]["velocity_index"]["score"] == 100.0


# --- weekly history + backfill ----------------------------------------------

def test_iso_week_start_is_the_monday(velocity_report):
    from datetime import date
    m = velocity_report
    assert m._iso_week_start(date(2026, 6, 30)) == "2026-06-29"   # Tue → that Monday
    assert m._iso_week_start(date(2026, 6, 29)) == "2026-06-29"   # Monday → itself


def test_history_point_extracts_scores_and_stale(velocity_report):
    m = velocity_report
    window = {
        "buckets": {"Widget": {"velocity_index": {"score": 72.0}},
                    "Globex": {"velocity_index": {"score": 55.5}}},
        "total": {"velocity_index": {"score": 66.0}, "pr_stale": True},
    }
    pt = m._history_point(window, "2026-06-29", "2026-06-30")
    assert pt == {"week": "2026-06-29", "date": "2026-06-30", "total": 66.0,
                  "buckets": {"Widget": 72.0, "Globex": 55.5}, "pr_stale": True}


def test_upsert_history_replaces_same_week_and_sorts(velocity_report, tmp_path):
    m = velocity_report
    path = tmp_path / "velocity-history.jsonl"
    m.upsert_history({"week": "2026-06-22", "total": 60.0}, path)
    m.upsert_history({"week": "2026-06-15", "total": 58.0}, path)
    m.upsert_history({"week": "2026-06-22", "total": 64.0}, path)   # same week → replace
    rows = m._load_jsonl(path)
    assert [r["week"] for r in rows] == ["2026-06-15", "2026-06-22"]  # sorted, deduped
    assert rows[1]["total"] == 64.0                                   # latest value wins


def test_backfill_skips_existing_and_stale_weeks(velocity_report, monkeypatch, tmp_path):
    from datetime import datetime, timezone
    m = velocity_report
    path = tmp_path / "velocity-history.jsonl"
    # a real (live-recorded) point already exists for one of the weeks we'd backfill.
    m.upsert_history({"week": "2026-06-22", "total": 99.0, "date": "2026-06-24"}, path)

    calls = []

    def fake_build_window(days, asof, prev=None, until=None):
        calls.append(asof.date().isoformat())
        # the oldest reconstructed week's fetch "failed" (stale) → must be skipped.
        stale = asof.date().isoformat() == "2026-06-08"
        vi = {"velocity_index": {"score": 70.0}}
        return {"buckets": {"Widget": dict(vi)},
                "total": {**vi, "pr_stale": stale}}
    monkeypatch.setattr(m, "build_window", fake_build_window)
    monkeypatch.setattr(m, "attach_index", lambda w, b: None)   # scores already stubbed in

    now = datetime(2026, 6, 30, tzinfo=timezone.utc)  # Tue; this Monday = 2026-06-29
    n = m.backfill_history(3, now, {}, path)
    weeks = [r["week"] for r in m._load_jsonl(path)]
    # weeks looked at: 06-22 (existing, skipped before build), 06-15, 06-08 (stale, skipped)
    assert "2026-06-22" not in calls              # existing week never recomputed
    assert weeks == ["2026-06-15", "2026-06-22"]  # 06-08 dropped as stale; existing kept
    assert n == 1  # return is newly-reconstructed points (06-15 only), not the file total
    # the pre-existing point is untouched (not overwritten by backfill)
    assert next(r for r in m._load_jsonl(path) if r["week"] == "2026-06-22")["total"] == 99.0


def test_gh_pr_metrics_until_bounds_the_merged_range(velocity_report, monkeypatch):
    m = velocity_report
    monkeypatch.setattr(m.GA, "read_token_env", _fake_read_token_env)
    seen = {}

    def capture(args, env, tries=3):
        seen["args"] = args
        return []
    monkeypatch.setattr(m, "_gh_json", capture)
    m.gh_pr_metrics("widget", "2026-06-01")
    assert "merged:>=2026-06-01" in seen["args"]              # live: open-ended
    m.gh_pr_metrics("widget", "2026-06-01", "2026-06-08")
    assert "merged:2026-06-01..2026-06-08" in seen["args"]    # as-of: bounded both ends


def _tiny_repo(path, files):
    """A real one-commit git repo, so the pathspec is exercised by git itself
    rather than by a stub that would agree with whatever we wrote."""
    import subprocess
    path.mkdir(parents=True)
    def run(*a):
        subprocess.run(["git", "-C", str(path), *a], capture_output=True, check=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "T")
    for name, body in files.items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    run("add", "-A")
    run("commit", "-qm", "seed")
    return path


def test_markdown_is_not_a_line_of_code(velocity_report, monkeypatch, tmp_path):
    """The operator, 2026-09-05: "LOC is rough anyway, but adding *.md distorts it even
    more." `knowledge` reported 935,175 net lines over 30 days off an import of
    928,787 lines on a single day — one migration wearing the shape of velocity.

    Both measures have to drop the prose, not just the windowed one: `loc_now`
    feeds the all-time cell and `git_metrics` the 30-day cell, and an exclusion
    applied to one of them would make the two disagree in a way that reads as a
    data bug rather than as a missing filter.
    """
    p = _tiny_repo(tmp_path / "kb", {
        "doc.md": "prose\n" * 100,
        "projects/platform/adr.md": "more prose\n" * 50,
        "scripts/run.py": "x = 1\n" * 10,
    })
    monkeypatch.setattr(velocity_report, "repo_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "mirror_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "main_ref", lambda r: "main")

    metrics = velocity_report.git_metrics("kb", "2000-01-01T00:00:00Z")

    assert metrics["loc_added"] == 10, "only scripts/run.py should count"
    assert velocity_report.loc_now("kb") == 10


def test_the_exclusion_spares_code_that_merely_sits_beside_prose(velocity_report,
                                                                monkeypatch, tmp_path):
    """The blanket pattern is wider than the KB — a README in a code repo goes
    too, and that is intended. What must NOT go is the code around it, which is
    the failure mode of excluding a repo or a directory instead of a filetype.
    """
    p = _tiny_repo(tmp_path / "widget", {
        "README.md": "readme\n" * 200,
        "src/app.py": "y = 2\n" * 30,
        "docs/guide.md": "guide\n" * 80,
    })
    monkeypatch.setattr(velocity_report, "repo_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "mirror_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "main_ref", lambda r: "main")

    assert velocity_report.git_metrics("widget", "2000-01-01T00:00:00Z")["loc_added"] == 30
    assert velocity_report.loc_now("widget") == 30


def test_a_stale_base_branch_does_not_get_its_content_counted_twice(velocity_report,
                                                                   monkeypatch, tmp_path):
    """The bug `--first-parent` fixes, reproduced rather than described.

    `knowledge` reported 1,067,337 net lines against a true 141,790 because
    branches cut from a pre-migration base carried the corpus in their own
    commits. Summing every commit counts that content even though the merge
    discarded it, so it lands in the metric without ever landing in the tree.

    THE FIXTURE HAS TO DISCARD THE BRANCH'S VERSION, and that is the whole
    subtlety. A first attempt gave both sides BYTE-IDENTICAL content, which
    reproduced nothing: git's history simplification prunes the redundant commit
    as TREESAME under the `-- .` pathspec, so the unfixed script scored it
    correctly and the test passed against the very bug it was written for. Here
    the two sides differ and `-X ours` keeps main's, so the branch's 100 lines
    are real to `git log` and absent from the result.

    Counting every commit gives 202 for a tree holding 102 lines. Walking
    first-parent gives 102, which is what `loc_now` independently measures.
    """
    import subprocess
    p = tmp_path / "kb"
    p.mkdir()

    def run(*a):
        subprocess.run(["git", "-C", str(p), *a], capture_output=True, check=True)

    def head():
        return subprocess.run(["git", "-C", str(p), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()

    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "T")
    (p / "a.py").write_text("a = 1\n")
    run("add", "-A")
    run("commit", "-qm", "base")
    base = head()

    (p / "big.py").write_text("".join(f"m{i}\n" for i in range(100)))
    run("add", "-A")
    run("commit", "-qm", "the corpus, on main")

    run("checkout", "-q", "-b", "stale", base)
    (p / "big.py").write_text("".join(f"s{i}\n" for i in range(100)))
    (p / "small.py").write_text("x = 1\n")
    run("add", "-A")
    run("commit", "-qm", "the corpus again, from a stale base")

    run("checkout", "-q", "main")
    run("merge", "-q", "--no-ff", "-X", "ours", "-m", "merge stale", "stale")

    monkeypatch.setattr(velocity_report, "repo_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "mirror_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "main_ref", lambda r: "main")

    tree = 1 + 100 + 1                      # a.py, main's big.py, small.py
    assert velocity_report.loc_now("kb") == tree

    added = velocity_report.git_metrics("kb", "2000-01-01T00:00:00Z")["loc_added"]
    assert added == tree, (
        "first-parent must not count the discarded branch copy; summing every "
        "commit gives 202 against a 102-line tree")


def test_work_merged_inside_the_window_counts_even_if_its_commit_predates_it(
        velocity_report, monkeypatch, tmp_path):
    """The other direction the traversal gets wrong, and the one that matters
    most here because this tool ONLY ever runs windowed.

    A branch commit dated before `--since` is filtered out of a full traversal,
    even when the merge that put it on main falls inside the window. So the
    work landed in the period and the metric does not see it. `--first-parent`
    reads it off the merge's diff against main, where it belongs.

    Measured on this exact fixture: full traversal 10, first-parent 30, for a
    branch that contributed 20 lines to main during the window.

    THIS REPLACED A TEST THAT ASSERTED THE SAME NUMBER UNDER EVERY VARIANT.
    Its predecessor built a well-formed branch inside the window and asserted
    31, which `git log`, `--first-parent`, `--no-merges` and `--first-parent -m`
    all produce — so it would have passed against the unfixed script while its
    docstring claimed to guard the fix. Only a bare `-m` moved it. That is the
    third instance in this PR of a green test meaning less than its name.
    """
    import subprocess
    p = tmp_path / "widget"
    p.mkdir()

    def run(*a, when=None):
        env = None
        if when:
            import os
            env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        subprocess.run(["git", "-C", str(p), *a], capture_output=True, check=True, env=env)

    OLD, NEW = "2026-01-01T00:00:00Z", "2026-09-01T00:00:00Z"
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "T")
    (p / "a.py").write_text("a = 1\n")
    run("add", "-A")
    run("commit", "-qm", "base", when=OLD)

    run("checkout", "-q", "-b", "feature")
    (p / "feature.py").write_text("f = 1\n" * 20)
    run("add", "-A")
    run("commit", "-qm", "feature, before the window", when=OLD)

    run("checkout", "-q", "main")
    (p / "main.py").write_text("m = 1\n" * 10)
    run("add", "-A")
    run("commit", "-qm", "on main, inside the window", when=NEW)
    run("merge", "-q", "--no-ff", "-m", "merge feature, inside the window",
        "feature", when=NEW)

    monkeypatch.setattr(velocity_report, "repo_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "mirror_path", lambda r: p)
    monkeypatch.setattr(velocity_report, "main_ref", lambda r: "main")

    added = velocity_report.git_metrics("widget", "2026-06-01T00:00:00Z")["loc_added"]
    assert added == 30, (
        "the branch's 20 lines reached main inside the window; a full traversal "
        "filters its commit out by date and reports 10")


# --- the producer trusting a working checkout instead of the authoritative ref
# (2026-09-07). Three defects of one shape: shallowness, HEAD-relative decision
# counts, and an --out that redirected only half the output set. Each test below
# was confirmed RED against the unfixed script before the fix landed. ----------

def _repo_with_real_history(path, *, branch="main"):
    """A real git repo with a real history — these defects live in git's own
    behaviour, so a stubbed _git would test the stub."""
    import subprocess
    path.mkdir(parents=True, exist_ok=True)

    def run(*a, when=None):
        env = None
        if when:
            import os
            env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        subprocess.run(["git", "-C", str(path), *a], capture_output=True, check=True, env=env)

    run("init", "-q", "-b", branch)
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "T")
    return run


def test_is_shallow_tells_a_grafted_clone_from_a_complete_one(velocity_report, tmp_path):
    """The defect this guards produced NO distinguishing evidence: ~/Convivy/knowledge
    was shallow at 337 commits from 2026-08-23 to 2026-09-06 and the rollup reported
    its truncated counts as measurement. A shallow repo and a young repo count alike,
    so the only way to know is to ask git.

    Asserted in BOTH directions on real clones, because a check that only ever sees
    the failing state cannot show it distinguishes anything."""
    import subprocess
    m = velocity_report
    origin = tmp_path / "origin"
    run = _repo_with_real_history(origin)
    for i in range(5):
        (origin / f"f{i}.txt").write_text(f"{i}\n")
        run("add", "-A")
        run("commit", "-qm", f"commit {i}")

    deep, shallow = tmp_path / "deep", tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", str(origin), str(deep)],
                   capture_output=True, check=True)
    subprocess.run(["git", "clone", "-q", "--depth", "1", "file://" + str(origin), str(shallow)],
                   capture_output=True, check=True)

    paths = {"deep-repo": deep, "shallow-repo": shallow}
    original_repo_path, original_mirror_path = m.repo_path, m.mirror_path
    m.repo_path = lambda r: paths.get(r, original_repo_path(r))
    m.mirror_path = lambda r: paths.get(r, original_mirror_path(r))
    try:
        assert m.is_shallow("shallow-repo") is True, "a --depth 1 clone must read as shallow"
        assert m.is_shallow("deep-repo") is False, (
            "a complete clone must read as whole — a check that says 'shallow' for "
            "everything would pass the assertion above and mean nothing")
        assert m.is_shallow("no-such-repo") is False, (
            "a path that is not a git repo contributes nothing to the counts either "
            "way, so it must not be reported as truncated history")
    finally:
        m.repo_path = original_repo_path
        m.mirror_path = original_mirror_path


def test_build_reports_which_buckets_have_truncated_history(velocity_report, monkeypatch):
    """`degraded` is always present and names the affected buckets, so a renderer
    reads one field instead of inferring truncation from numbers that cannot show
    it. Orient's /velocity carried a hand-written note for exactly this.

    READS `build()`'s ACTUAL RETURN VALUE. The first version of this test called
    `shallow_repos()` and then re-derived the bucket filter with a copy of the
    comprehension inside `build()`, so it tested its own duplicate: a `build()`
    that hardcoded `[]`, dropped a key, or swapped the two fields would have left
    it green (reviewer, round 1)."""
    from datetime import datetime, timezone
    m = velocity_report
    monkeypatch.setattr(m, "BUCKETS", {"Truncated": ["a", "b"], "Whole": ["c"]})
    monkeypatch.setattr(m, "build_window", lambda *a, **k: {"buckets": {}, "total": {}})
    monkeypatch.setattr(m, "build_alltime", lambda *a, **k: {})
    monkeypatch.setattr(m, "attach_index", lambda *a, **k: None)
    now = datetime(2026, 9, 7, tzinfo=timezone.utc)

    monkeypatch.setattr(m, "is_shallow", lambda r: r == "b")
    deg = m.build(now)["degraded"]
    assert deg["shallow_repos"] == ["b"], "build() must report the shallow repo it found"
    assert deg["shallow_buckets"] == ["Truncated"], (
        "the bucket holding the shallow repo must be named, and the whole one must not — "
        "swapping the two fields or filtering the wrong way round has to fail here")

    monkeypatch.setattr(m, "is_shallow", lambda r: False)
    assert m.build(now)["degraded"] == {
        "shallow_repos": [], "shallow_buckets": [],
        "mirror_errors": {}, "mirror_error_buckets": [],
    }, (
        "the healthy state must be present as empty lists/dict rather than a missing "
        "field — a consumer has to be able to tell 'checked, all whole' from 'never checked'")

    # a GitHub bucket repo whose owned mirror couldn't be created/refreshed this
    # run is named, with its reason, and its bucket flagged — same shape as a
    # shallow repo, never silently skipped or folded into shallow_repos.
    deg2 = m.build(now, mirror_errors={"c": "clone of convivy/c's mirror failed: boom"})["degraded"]
    assert deg2["mirror_errors"] == {"c": "clone of convivy/c's mirror failed: boom"}
    assert deg2["mirror_error_buckets"] == ["Whole"]
    assert deg2["shallow_repos"] == [] and deg2["shallow_buckets"] == [], (
        "a mirror failure must not be reported as a shallow repo")


# --- a GitHub bucket repo is counted from velocity-report's OWN mirror, never
# a crew's working checkout (issue_01M8KSK3ZGYVXJR0ZKKNF90D8C: the 2026-11-29
# occurrence where <root>/knowledge and <root>/sous-chef were shallow crew
# checkouts, under-counting commits and over-counting net LOC) ---------------

def _repo_with_n_commits(path, n, *, branch="main"):
    """A real git repo with `n` commits, one new file each — real history for
    the counting functions to walk, rather than a stub that would agree with
    whatever a test writes."""
    import subprocess
    path.mkdir(parents=True, exist_ok=True)

    def run(*a):
        subprocess.run(["git", "-C", str(path), *a], capture_output=True, check=True)

    run("init", "-q", "-b", branch)
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "T")
    for i in range(n):
        (path / f"f{i}.txt").write_text(f"{i}\n")
        run("add", "-A")
        run("commit", "-qm", f"commit {i}")
    return run


def test_counts_for_a_github_repo_come_from_the_owned_mirror_not_the_shallow_crew_checkout(
        velocity_report, tmp_path, monkeypatch):
    """The fixture the occurrence names: a crew checkout that is shallow (so
    counting against it under-reports commits and over-reports net LOC at
    the graft), and velocity-report's own full clone standing in for the
    owned mirror this run must count from instead. Local `file://` remotes
    throughout; no real GitHub reached.

    RED against the pre-fix code: pointed at the crew checkout's own
    `repo_path`, `is_shallow`/`commits_total`/`git_metrics` would read the
    shallow clone's truncated history instead of the real one asserted
    below — confirmed by running this assertion against the code as it
    stood at f23fa471d, where `repo_path`/`main_ref` named the crew checkout
    directly with no `counting_path` indirection to retarget."""
    import subprocess

    origin = tmp_path / "origin.git"
    _repo_with_n_commits(origin, 5)

    crew = tmp_path / "crew"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(crew)],
                   capture_output=True, check=True)

    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--mirror", f"file://{origin}", str(mirror)],
                   capture_output=True, check=True)

    m = velocity_report
    monkeypatch.setattr(m, "repo_path", lambda r: crew)
    monkeypatch.setattr(m, "mirror_path", lambda r: mirror)

    assert m.counting_path("widget") == mirror
    assert m.is_shallow("widget") is False, (
        "the OWNED MIRROR is whole, even though the crew checkout is shallow")
    assert m.commits_total("widget") == 5
    metrics = m.git_metrics("widget", "2000-01-01T00:00:00Z")
    assert metrics["commits"] == 5 and metrics["has_local"] is True

    # the crew checkout was never touched: still shallow at its own clone depth
    still_shallow = subprocess.run(
        ["git", "-C", str(crew), "rev-parse", "--is-shallow-repository"],
        capture_output=True, text=True, check=True).stdout.strip()
    assert still_shallow == "true", (
        "velocity-report must never fetch/unshallow the crew checkout")


def test_a_failed_mirror_fetch_marks_the_repo_degraded_and_never_touches_the_crew_checkout(
        velocity_report, monkeypatch):
    """`git_fetch`'s own `MirrorError` handling (verified above) never reads
    or writes `_git`/the crew checkout; this pins the other half — the
    reason it returns is exactly what `main()` threads into
    `degraded.mirror_errors`, naming the repo and its bucket rather than
    silently skipping it or falling back to the crew checkout's own,
    possibly-shallow, history."""
    from datetime import datetime, timezone
    m = velocity_report
    monkeypatch.setattr(m, "BUCKETS", {"Widget": ["widget"]})

    def boom(r):
        raise m.MirrorError("clone of convivy/widget's mirror failed: network unreachable")
    monkeypatch.setattr(m, "ensure_mirror", boom)

    touched_crew_checkout: list = []
    monkeypatch.setattr(m, "_git", lambda *a, **k: touched_crew_checkout.append(a) or None)

    err = m.git_fetch("widget")
    assert err == "clone of convivy/widget's mirror failed: network unreachable"
    assert touched_crew_checkout == [], (
        "a failed mirror fetch must never fall back to the crew checkout")

    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    monkeypatch.setattr(m, "build_window", lambda *a, **k: {"buckets": {}, "total": {}})
    monkeypatch.setattr(m, "build_alltime", lambda *a, **k: {})
    monkeypatch.setattr(m, "attach_index", lambda *a, **k: None)
    monkeypatch.setattr(m, "is_shallow", lambda r: False)

    deg = m.build(now, mirror_errors={"widget": err})["degraded"]
    assert deg["mirror_errors"] == {"widget": err}
    assert deg["mirror_error_buckets"] == ["Widget"]
    assert deg["shallow_repos"] == [] and deg["shallow_buckets"] == []


def test_counting_ignores_the_crew_checkouts_origin_remote_entirely(
        velocity_report, tmp_path, monkeypatch):
    """The finding this closes (security-reviewer, round 2 on PR #1301): a
    repo's crew-writable checkout `origin` remote must never steer whether
    counting reads the checkout or velocity-report's own mirror. A crew
    session can rewrite its own checkout's `origin` to any URL, including a
    non-GitHub one — that write must have zero effect, so every bucket repo
    counts from its mirror regardless, and nothing in `counting_path`,
    `commits_total` or `is_shallow` ever runs git against the checkout to
    find out.

    RED against fc864a41f: `counting_path` there calls the then-existing
    `_is_on_github`, which runs `git remote get-url origin` INSIDE the
    checkout (via `_git`) to decide, and on this non-GitHub origin returns
    `repo_path` (the checkout) rather than the mirror — confirmed below by
    running this test against that commit's `bin/velocity-report`, where it
    fails on the `AssertionError` from the patched `_git` the moment
    `counting_path` reads the checkout's remote."""
    import subprocess

    origin = tmp_path / "origin.git"
    _repo_with_n_commits(origin, 5)

    # The crew's own checkout — a full clone whose `origin` any session in
    # the crew can rewrite, here to a synthetic, non-GitHub URL.
    crew = tmp_path / "crew"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(crew)],
                   capture_output=True, check=True)
    subprocess.run(["git", "-C", str(crew), "remote", "set-url", "origin",
                    "https://git.example.invalid/example-repo.git"],
                   capture_output=True, check=True)

    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--mirror", f"file://{origin}", str(mirror)],
                   capture_output=True, check=True)

    m = velocity_report
    monkeypatch.setattr(m, "repo_path", lambda r: crew)
    monkeypatch.setattr(m, "mirror_path", lambda r: mirror)

    def _must_not_touch_crew_checkout(*a, **k):
        raise AssertionError("counting must never run git against the crew checkout")
    monkeypatch.setattr(m, "_git", _must_not_touch_crew_checkout)

    assert m.counting_path("example-repo") == mirror
    assert m.commits_total("example-repo") == 5
    assert m.is_shallow("example-repo") is False


def test_adrs_minted_counts_against_main_not_the_checkouts_head(velocity_report,
                                                                monkeypatch, tmp_path):
    """~/Convivy/knowledge is a SHARED checkout every agent on this machine reads,
    and branch work in it is a known hazard with a written rescue procedure. This
    `git log` carried no ref until 2026-09-07, so it followed HEAD and counted an
    unmerged ADR as minted history — a number that lands on /velocity with nothing
    marking it degraded.

    RED against the unfixed script: with HEAD on the branch it returned 1."""
    m = velocity_report
    kb = tmp_path / "knowledge"
    run = _repo_with_real_history(kb)
    (kb / "README.md").write_text("x\n")
    run("add", "-A")
    run("commit", "-qm", "root", when="2026-09-01T00:00:00Z")

    adr = kb / "projects" / "platform" / "decisions"
    adr.mkdir(parents=True)
    run("checkout", "-q", "-b", "unmerged")
    (adr / "0099-not-merged-yet.md").write_text("# draft\n")
    run("add", "-A")
    run("commit", "-qm", "an ADR that only exists on a branch", when="2026-09-02T00:00:00Z")

    monkeypatch.setattr(m, "repo_path", lambda r: kb)
    monkeypatch.setattr(m, "mirror_path", lambda r: kb)
    monkeypatch.setattr(m, "main_ref", lambda r: "main")

    assert m.adrs_minted("2026-08-01T00:00:00Z") == {}, (
        "an ADR sitting on an unmerged branch is not minted history; counting it "
        "means the checkout's HEAD is being measured instead of main")

    run("checkout", "-q", "main")
    run("merge", "-q", "--no-ff", "-m", "merge the ADR", "unmerged",
        when="2026-09-03T00:00:00Z")
    assert m.adrs_minted("2026-08-01T00:00:00Z") == {"Engineering-internal": 1}, (
        "once merged to main the same ADR must count — otherwise this test would "
        "pass against a function that always returns nothing")

    # `until_iso` alongside the ref, the combination as-of history reconstruction
    # uses, proving the two coexist rather than one swallowing the other
    # (reviewer, round 1).
    #
    # THE BOUND IS AGAINST THE ADR COMMIT'S OWN DATE (2026-09-02), not the merge's
    # (2026-09-03). `git log --until` filters each commit by its own timestamp
    # while walking, so a bound between the two still admits it — the first
    # version of this assertion used 2026-09-02 and went red for that reason.
    assert m.adrs_minted("2026-08-01T00:00:00Z", "2026-09-01T12:00:00Z") == {}, (
        "an upper bound before the ADR's own commit must exclude it, ref still applied")


def test_arch_entries_counts_against_main_not_the_checkouts_head(velocity_report,
                                                                 monkeypatch, tmp_path):
    """Same defect, same fix, the other call site. ~/Convivy/substrate is a working
    checkout committed in directly."""
    m = velocity_report
    sub = tmp_path / "substrate"
    run = _repo_with_real_history(sub)
    # The root commit sits BEFORE the window, so main contributes nothing to the
    # count on its own and the assertion below is about the branch alone.
    (sub / "decisions.md").write_text("# log\n\n## ARCH-001 the first\n")
    run("add", "-A")
    run("commit", "-qm", "root", when="2026-01-01T00:00:00Z")

    run("checkout", "-q", "-b", "unmerged")
    (sub / "decisions.md").write_text("# log\n\n## ARCH-001 the first\n\n## ARCH-002 unmerged\n")
    run("add", "-A")
    run("commit", "-qm", "an ARCH entry on a branch", when="2026-09-02T00:00:00Z")

    monkeypatch.setattr(m, "repo_path", lambda r: sub)
    monkeypatch.setattr(m, "mirror_path", lambda r: sub)
    monkeypatch.setattr(m, "main_ref", lambda r: "main")

    assert m.arch_entries("2026-08-15T00:00:00Z") == 0, (
        "ARCH-002 is on an unmerged branch; counting it measures HEAD, not main")

    run("checkout", "-q", "main")
    run("merge", "-q", "--no-ff", "-m", "merge it", "unmerged", when="2026-09-03T00:00:00Z")
    assert m.arch_entries("2026-08-15T00:00:00Z") == 1, (
        "after the merge it must count — otherwise a function returning 0 forever "
        "would satisfy the assertion above")

    # Bounded before the ARCH entry's own commit (2026-09-02), for the reason
    # spelled out in the adrs_minted test above.
    assert m.arch_entries("2026-08-15T00:00:00Z", "2026-09-01T12:00:00Z") == 0, (
        "the same upper-bound check as adrs_minted: the ref and --until must both "
        "apply, rather than the newly-inserted ref displacing the bound")


# --- adrs_minted / arch_entries must count against the OWNED MIRROR, not the
# crew checkout, when the mirror is ahead (shadow reviewer, round 1 blocking:
# every other counting path moved to `_git_counted` on 24afb7cd7, but these
# two kept reading `_git` — the crew checkout — while `main_ref` could already
# name a commit that only exists in the mirror) -----------------------------

def test_adrs_minted_counts_from_the_mirror_when_it_is_ahead_of_a_shallow_crew_checkout(
        velocity_report, tmp_path, monkeypatch):
    """An ADR committed to the knowledge repo AFTER the crew checkout was
    taken (here, a shallow clone) must still be counted — `adrs_minted` has
    to read `counting_path("knowledge")` (the owned mirror), not
    `repo_path("knowledge")` (the crew checkout), for the same reason
    `git_metrics`/`is_shallow`/`commits_total` already do.

    `main_ref` is NOT stubbed here, deliberately: stubbing it is exactly what
    let `adrs_minted` keep reading `_git` (the crew checkout) while every
    other counting path in this file moved to `_git_counted` (the mirror),
    with nothing catching the mismatch.

    RED against 24afb7cd7: `_git("knowledge", ...)` runs `git log <mirror's
    sha>` against the shallow crew checkout, which does not have that commit
    at all, so the command fails and `adrs_minted` silently returns `{}`."""
    import subprocess
    m = velocity_report

    origin = tmp_path / "origin"
    run = _repo_with_real_history(origin)
    (origin / "README.md").write_text("x\n")
    run("add", "-A")
    run("commit", "-qm", "root", when="2026-09-01T00:00:00Z")

    # the crew checkout: a shallow clone taken BEFORE the ADR lands
    crew = tmp_path / "crew"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(crew)],
                   capture_output=True, check=True)

    adr = origin / "projects" / "platform" / "decisions"
    adr.mkdir(parents=True)
    (adr / "0099-minted-after-the-crew-checkout.md").write_text("# decided\n")
    run("add", "-A")
    run("commit", "-qm", "an ADR minted after the crew checkout was taken",
        when="2026-09-02T00:00:00Z")

    # the owned mirror: a fresh, full clone taken AFTER the ADR landed
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--mirror", f"file://{origin}", str(mirror)],
                   capture_output=True, check=True)

    monkeypatch.setattr(m, "repo_path", lambda r: crew)
    monkeypatch.setattr(m, "mirror_path", lambda r: mirror)

    assert m.adrs_minted("2026-08-01T00:00:00Z") == {"Engineering-internal": 1}, (
        "the ADR landed on the mirror after the crew checkout was taken; it "
        "must still be counted from the mirror")


def test_arch_entries_counts_from_the_mirror_when_it_is_ahead_of_a_shallow_crew_checkout(
        velocity_report, tmp_path, monkeypatch):
    """Same defect, same fix, the other call site: an ARCH entry committed to
    substrate AFTER the crew checkout was taken must still be counted from
    the owned mirror. `main_ref` is NOT stubbed, for the same reason as the
    `adrs_minted` test above."""
    import subprocess
    m = velocity_report

    origin = tmp_path / "origin"
    run = _repo_with_real_history(origin)
    (origin / "decisions.md").write_text("# log\n\n## ARCH-001 the first\n")
    run("add", "-A")
    run("commit", "-qm", "root", when="2026-01-01T00:00:00Z")

    crew = tmp_path / "crew"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(crew)],
                   capture_output=True, check=True)

    (origin / "decisions.md").write_text(
        "# log\n\n## ARCH-001 the first\n\n## ARCH-002 minted after the crew checkout\n")
    run("add", "-A")
    run("commit", "-qm", "an ARCH entry minted after the crew checkout was taken",
        when="2026-09-02T00:00:00Z")

    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--mirror", f"file://{origin}", str(mirror)],
                   capture_output=True, check=True)

    monkeypatch.setattr(m, "repo_path", lambda r: crew)
    monkeypatch.setattr(m, "mirror_path", lambda r: mirror)

    assert m.arch_entries("2026-08-15T00:00:00Z") == 1, (
        "the ARCH entry landed on the mirror after the crew checkout was "
        "taken; it must still be counted from the mirror")


def test_out_redirects_the_history_and_baseline_too(velocity_report, monkeypatch, tmp_path):
    """`--out` pointed only the snapshot at a scratch path while the history and
    baseline stayed module constants, so the obvious way to test this producer —
    run it to a temp file — appended to the live trend series.

    RED against the unfixed script on BOTH halves, which took two goes. The first
    version stubbed `_load_baseline` to return a dict unconditionally, so
    `baseline` was never None, the mint branch never ran, and the baseline
    assertion passed vacuously against fixed and unfixed alike — the test failed
    on the history assertion above it and the baseline one never executed
    (reviewer, round 1). Stubbing `compute_baseline` instead leaves the real
    `_load_baseline` reading the real path, so the mint branch runs and actually
    writes."""
    m = velocity_report
    live, scratch = tmp_path / "live", tmp_path / "scratch"
    live.mkdir()
    monkeypatch.setattr(m, "HISTORY_PATH", live / "velocity-history.jsonl")
    monkeypatch.setattr(m, "BASELINE_PATH", live / "velocity-baseline.json")

    w = {"total": {"velocity_index": {"score": 1.0}, "pr_stale": False}, "buckets": {}}
    monkeypatch.setattr(m, "build", lambda *a, **k: {
        "generated_at": "2026-09-07T00:00:00",
        "degraded": {"shallow_repos": [], "shallow_buckets": [],
                     "mirror_errors": {}, "mirror_error_buckets": []},
        "windows": {str(m.INDEX_WINDOW): w},
    })
    monkeypatch.setattr(m.signal_client, "token", lambda: None)
    # Only the expensive computation is stubbed. `_load_baseline` stays real, so it
    # reads the path main() hands it, finds nothing there, and the mint branch fires.
    monkeypatch.setattr(m, "compute_baseline", lambda *a, **k: {
        "created": "2026-09-07", "window_days": 90, "per_week": {}})

    assert m.main(["--out", str(scratch / "velocity.json")]) == 0

    assert (scratch / "velocity.json").exists(), "the snapshot went to the scratch path"
    assert (scratch / "velocity-history.jsonl").exists(), (
        "the history must follow --out, so a test run has a complete output set")
    assert (scratch / "velocity-baseline.json").exists(), (
        "the freshly minted baseline must follow --out too — without this the "
        "assertion below passes whether or not the baseline half was ever fixed")
    assert not (live / "velocity-history.jsonl").exists(), (
        "a run redirected with --out must not append to the live trend series")
    assert not (live / "velocity-baseline.json").exists(), (
        "nor re-freeze the live baseline")


# --- Archives record (E39, CQ·643) -------------------------------------------


class _CreatedResp:
    status = 201
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _stub_build_for_main(m, monkeypatch, generated_at="2026-11-07T06:45:00"):
    """Stand in for the expensive `build()` so `main()` can be driven end to
    end without touching git or gh — the same shape
    `test_out_redirects_the_history_and_baseline_too` uses."""
    w = {"total": {"velocity_index": {"score": 1.0}, "pr_stale": False}, "buckets": {}}
    monkeypatch.setattr(m, "build", lambda *a, **k: {
        "generated_at": generated_at,
        "degraded": {"shallow_repos": [], "shallow_buckets": [],
                     "mirror_errors": {}, "mirror_error_buckets": []},
        "windows": {str(m.INDEX_WINDOW): w},
    })
    monkeypatch.setattr(m, "compute_baseline", lambda *a, **k: {
        "created": "2026-09-07", "window_days": 90, "per_week": {}})


def test_main_posts_the_velocity_report_snapshot(velocity_report, monkeypatch, tmp_path):
    m = velocity_report
    _stub_build_for_main(m, monkeypatch)
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)

    assert m.main(["--out", str(tmp_path / "velocity.json")]) == 0

    on_disk = (tmp_path / "velocity.json").read_text()
    snapshots = [p for p in posted if p["kind"] == "velocity-report"]
    assert len(snapshots) == 1
    body = snapshots[0]
    assert body["product"] == "platform"
    assert body["content"] == on_disk
    assert body["meta"]["job"] == "velocity-report"
    assert body["meta"]["generated_at"].endswith("+00:00"), (
        "the naive-local generated_at must be carried as an unambiguous UTC instant")


def test_main_posts_history_records_except_the_current_week(
        velocity_report, monkeypatch, tmp_path):
    m = velocity_report
    _stub_build_for_main(m, monkeypatch)
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    history_path = tmp_path / "velocity-history.jsonl"
    past_week = m._iso_week_start(
        (m.datetime.now(m.timezone.utc) - m.timedelta(weeks=3)).date())
    past_record = {"week": past_week, "date": past_week, "total": 10.0,
                   "buckets": {}, "pr_stale": False}
    m._write_jsonl([past_record], history_path)

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)

    assert m.main(["--out", str(tmp_path / "velocity.json")]) == 0

    on_disk_history = [json.loads(ln) for ln in history_path.read_text().splitlines()]
    assert len(on_disk_history) == 2          # the past week kept, this run's own week added
    history_posts = [p for p in posted if p["kind"] == "velocity-history-record"]
    assert len(history_posts) == 1            # the current week is still being refined
    assert history_posts[0]["product"] == "platform"
    assert json.loads(history_posts[0]["content"])["week"] == past_week


def test_post_history_records_posts_every_record_but_the_current_week(
        velocity_report, monkeypatch):
    m = velocity_report
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)

    week1 = {"week": "2026-10-19", "date": "2026-10-19", "total": 40.0,
             "buckets": {}, "pr_stale": False}
    week2 = {"week": "2026-10-26", "date": "2026-10-26", "total": 45.0,
             "buckets": {}, "pr_stale": False}
    current = {"week": "2026-11-02", "date": "2026-11-07", "total": 50.0,
               "buckets": {}, "pr_stale": False}

    m.post_history_records([week1, week2, current], current_week=current["week"])

    posted_weeks = {p["dedup_key"] for p in posted}
    assert posted_weeks == {"velocity-history-record:2026-10-19",
                            "velocity-history-record:2026-10-26"}


def test_post_history_records_dedup_key_is_derived_from_the_week(
        velocity_report, monkeypatch):
    m = velocity_report
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)

    record = {"week": "2026-10-26", "date": "2026-10-26", "total": 50.0,
              "buckets": {}, "pr_stale": False}

    m.post_history_records([record], current_week="2026-11-02")
    assert posted[0]["kind"] == "velocity-history-record"
    assert posted[0]["dedup_key"] == "velocity-history-record:2026-10-26"


def test_posting_the_same_history_record_twice_sends_the_same_dedup_key(
        velocity_report, monkeypatch):
    m = velocity_report
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)

    record = {"week": "2026-10-26", "date": "2026-10-26", "total": 50.0,
              "buckets": {}, "pr_stale": False}

    m.post_history_records([record], current_week="2026-11-02")
    m.post_history_records([record], current_week="2026-11-02")

    assert len(posted) == 2
    assert posted[0]["dedup_key"] == posted[1]["dedup_key"]


def test_a_past_weeks_dedup_key_is_unaffected_by_its_content_changing(
        velocity_report, monkeypatch):
    m = velocity_report
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")

    posted = []

    def fake_urlopen(req, timeout=None):
        posted.append(json.loads(req.data))
        return _CreatedResp()

    monkeypatch.setattr(m.signal_client.urllib.request, "urlopen", fake_urlopen)

    first_post = {"week": "2026-10-26", "date": "2026-10-26", "total": 50.0,
                  "buckets": {}, "pr_stale": False}
    later_post = {"week": "2026-10-26", "date": "2026-10-26", "total": 99.0,
                  "buckets": {}, "pr_stale": False}

    m.post_history_records([first_post], current_week="2026-11-02")
    m.post_history_records([later_post], current_week="2026-11-02")

    assert posted[0]["dedup_key"] == posted[1]["dedup_key"]


def test_report_file_still_written_when_the_snapshot_post_fails(
        velocity_report, monkeypatch, tmp_path):
    m = velocity_report
    _stub_build_for_main(m, monkeypatch)
    monkeypatch.setattr(m.signal_client, "post_report_snapshot", lambda *a, **k: "error:boom")

    assert m.main(["--out", str(tmp_path / "velocity.json")]) == 0
    assert (tmp_path / "velocity.json").exists()
    assert (tmp_path / "velocity-history.jsonl").exists()


def test_history_record_post_failure_logs_the_kind_and_reason_and_keeps_the_record(
        velocity_report, monkeypatch, tmp_path, capsys):
    m = velocity_report
    monkeypatch.setenv(m.signal_client.TOKEN_ENV, "t")
    monkeypatch.setattr(m.signal_client, "post_signal", lambda *a, **k: "error:boom")

    record = {"week": "2026-10-26", "date": "2026-10-26", "total": 50.0,
              "buckets": {}, "pr_stale": False}
    history_path = tmp_path / "velocity-history.jsonl"
    m._write_jsonl([record], history_path)

    m.post_history_records([record], current_week="2026-11-02")

    err = capsys.readouterr().err
    assert "velocity-history-record" in err
    assert "error:boom" in err
    assert m._load_jsonl(history_path) == [record], (
        "a failed post must never undo or alter the already-written disk record")
