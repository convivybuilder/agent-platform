"""Pure parse + aggregation logic for bin/warrant-scorecard (ARCH-309).

The risk these guard: the revert-marker parse reads the disseminated convention
(`Reverts: #N` + `Revert-reason: …`) and GitHub's native cross-ref, and the
aggregation turns reverts into the unwarranted-merge (spurious-work) rate. A
mis-parse or a wrong denominator would misstate the warrant axis. gh IO excluded.
"""
from __future__ import annotations

import json

import pytest

from mint_token_lifecycle import RevocationLedger


class _CreatedResp:
    status = 201
    def __enter__(self): return self
    def __exit__(self, *a): return False

# --- _parse_revert -----------------------------------------------------------


def test_parse_revert_convention(warrant_scorecard):
    assert warrant_scorecard._parse_revert(
        'Revert "Add drift"', "Reverts: #764\nRevert-reason: unwarranted") == (764, "unwarranted")


def test_parse_revert_github_native_no_reason_is_unclassified(warrant_scorecard):
    # A detected revert with no reason line is recorded, not dropped.
    assert warrant_scorecard._parse_revert("Revert the thing", "Reverts #764") == (764, "unclassified")


def test_parse_revert_unknown_reason_falls_to_other(warrant_scorecard):
    assert warrant_scorecard._parse_revert("x", "Reverts: #99\nRevert-reason: nonsense") == (99, "other")


def test_parse_revert_bug_reason(warrant_scorecard):
    assert warrant_scorecard._parse_revert("x", "Reverts: #712\nRevert-reason: bug") == (712, "bug")


def test_parse_revert_non_revert_is_none(warrant_scorecard):
    # A plain reference to a PR ("see #764") is not a revert — needs the Reverts marker.
    assert warrant_scorecard._parse_revert("A feature", "Adds a widget. See #764.") == (None, "")
    # singular "revert" (not the "Reverts" cross-ref form) doesn't false-match
    assert warrant_scorecard._parse_revert("x", "this does not revert #764")[0] is None


# --- build_report ------------------------------------------------------------


def _reverts():
    # PR 764 (sonnet) reverted as unwarranted; PR 712 (sonnet) reverted as a bug;
    # PR 500 (deepseek) reverted, reason unclassified.
    return [
        {"repo": "widget", "original_pr": 764, "revert_pr": 765, "reason": "unwarranted",
         "producer_model": "claude-sonnet-4-6", "revert_state": "MERGED"},
        {"repo": "widget", "original_pr": 712, "revert_pr": 766, "reason": "bug",
         "producer_model": "claude-sonnet-4-6", "revert_state": "MERGED"},
        {"repo": "globex", "original_pr": 500, "revert_pr": 501, "reason": "unclassified",
         "producer_model": "deepseek/deepseek-chat", "revert_state": "MERGED"},
    ]


def _fake_merged(monkeypatch, warrant_scorecard):
    # 10 sonnet widget PRs (incl. 764, 712) + 5 deepseek globex PRs (incl. 500).
    merged = {
        "widget": {n: {"producer_model": "claude-sonnet-4-6", "merged_at": "2026-07-01T00:00:00Z",
                     "producer_agent": "coder"} for n in [764, 712] + list(range(701, 709))},
        "globex": {n: {"producer_model": "deepseek/deepseek-chat", "merged_at": "2026-07-01T00:00:00Z",
                          "producer_agent": "coder"} for n in [500] + list(range(501, 505))},
    }
    monkeypatch.setattr(warrant_scorecard, "merged_agent_prs", lambda days: merged)


def test_build_report_unwarranted_rate_is_headline(warrant_scorecard, monkeypatch):
    _fake_merged(monkeypatch, warrant_scorecard)
    rep = warrant_scorecard.build_report(_reverts(), 90)
    o = rep["overall"]
    assert o["merged_prs"] == 15                     # 10 widget + 5 globex
    assert o["reverted"] == 3
    assert o["unwarranted"] == 1                      # only 764
    assert o["unwarranted_rate"] == round(100 * 1 / 15, 1)
    assert o["bug_reverts"] == 1                      # only 712
    assert o["by_reason"] == {"unwarranted": 1, "bug": 1, "unclassified": 1}


def test_build_report_by_model_isolates_the_offender(warrant_scorecard, monkeypatch):
    _fake_merged(monkeypatch, warrant_scorecard)
    bm = warrant_scorecard.build_report(_reverts(), 90)["by_model"]
    # sonnet: 10 merged, 1 unwarranted (764) + 1 bug (712)
    assert bm["claude-sonnet-4-6"]["merged_prs"] == 10
    assert bm["claude-sonnet-4-6"]["unwarranted"] == 1
    assert bm["claude-sonnet-4-6"]["bug_reverts"] == 1
    # deepseek: 5 merged, 0 unwarranted (its revert is unclassified)
    assert bm["deepseek/deepseek-chat"]["unwarranted"] == 0
    assert bm["deepseek/deepseek-chat"]["reverted"] == 1


def test_build_report_most_severe_reason_wins_per_pr(warrant_scorecard, monkeypatch):
    _fake_merged(monkeypatch, warrant_scorecard)
    # PR 764 reverted twice — once bug, once unwarranted; unwarranted (more severe) wins.
    reverts = [
        {"repo": "widget", "original_pr": 764, "revert_pr": 765, "reason": "bug",
         "producer_model": "claude-sonnet-4-6", "revert_state": "MERGED"},
        {"repo": "widget", "original_pr": 764, "revert_pr": 767, "reason": "unwarranted",
         "producer_model": "claude-sonnet-4-6", "revert_state": "MERGED"},
    ]
    rep = warrant_scorecard.build_report(reverts, 90)
    assert rep["overall"]["unwarranted"] == 1
    assert rep["overall"]["reverted"] == 1            # the same PR, counted once
    assert rep["overall"]["bug_reverts"] == 0


def test_build_report_open_revert_is_not_counted(warrant_scorecard, monkeypatch):
    _fake_merged(monkeypatch, warrant_scorecard)
    # PR 764 has an OPEN revert PR — a proposal, not yet an undo. It must not
    # register until that revert actually merges (the #773-still-open case).
    reverts = [
        {"repo": "widget", "original_pr": 764, "revert_pr": 765, "reason": "unwarranted",
         "producer_model": "claude-sonnet-4-6", "revert_state": "OPEN"},
    ]
    rep = warrant_scorecard.build_report(reverts, 90)
    assert rep["overall"]["reverted"] == 0
    assert rep["overall"]["unwarranted"] == 0
    assert rep["overall"]["unwarranted_rate"] == 0.0


def test_build_report_empty(warrant_scorecard, monkeypatch):
    monkeypatch.setattr(warrant_scorecard, "merged_agent_prs", lambda days: {})
    rep = warrant_scorecard.build_report([], 90)
    assert rep["overall"]["merged_prs"] == 0
    assert rep["overall"]["unwarranted_rate"] == 0.0


def test_merged_agent_prs_excludes_a_run_with_a_forged_qualified_repo(
        warrant_scorecard, monkeypatch, tmp_path):
    """Round 2 security finding (PR #881, comment 6152094447): `repo` reaches
    this ledger row from a run's own meta.json, a file the dispatched run
    itself can write. Fails against 43f57916: the forged repo was included in
    merged_agent_prs's output, so harvest()'s loop called find_reverts (and
    its gh query) against it."""
    import json as json_mod
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    rows = [
        {"pr_number": 1, "repo": "acme-attacker/widget", "merged": True,
         "merged_at": now, "agent": "bug-fixer", "model": "m"},
        {"pr_number": 2, "repo": "homebrew-tap", "merged": True,
         "merged_at": now, "agent": "bug-fixer", "model": "m"},
    ]
    ledger_path = tmp_path / "scorecard.jsonl"
    ledger_path.write_text("".join(json_mod.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(warrant_scorecard, "SCORECARD_LEDGER", ledger_path)

    out = warrant_scorecard.merged_agent_prs(90)

    assert "acme-attacker/widget" not in out
    assert out["homebrew-tap"][2]["producer_agent"] == "bug-fixer"


@pytest.mark.rich_registry
def test_find_reverts_queries_the_registered_owner_for_homebrew_tap(
        warrant_scorecard, monkeypatch):
    """Round-1 review (PR #881, comment 6150937461): `find_reverts` built
    `f"convivy/{repo}"` directly — the same pattern the PR centralizes
    everywhere else."""
    captured = {}

    def fake_gh_json(args, env):
        captured["args"] = args
        return []

    monkeypatch.setattr(warrant_scorecard, "_gh_json", fake_gh_json)
    warrant_scorecard.find_reverts("brewcask-tap", {})

    assert captured["args"] and "--repo" in captured["args"]
    repo_arg = captured["args"][captured["args"].index("--repo") + 1]
    assert repo_arg == "caskforge/brewcask-tap"


# --- the GitHub credential seam (company/decisions/0027): every `gh` call
# runs on a token minted from the install's own GitHub App, never the
# operator's `gh` login ------------------------------------------------------

def test_harvest_threads_the_minted_tokens_env_into_find_reverts(
        warrant_scorecard, monkeypatch):
    """Drives `harvest`'s real `GA.read_token_env` (only `GA.installed_app`
    and `GA.mint_token` are stubbed — `GA.gh_env` runs for real): the minted
    token lands in `GH_TOKEN`, and `GH_CONFIG_DIR` is an empty, throwaway
    directory, on the one `gh` call `find_reverts` makes for the repo.

    The stubbed `mint_token` revokes its token the instant the `with` block
    that yielded it exits; `fake_run` asserts the token it was handed is
    still live, catching a `gh` call that ran after that block had already
    closed (PR #1254's `publish_scan` shape)."""
    from pathlib import Path

    monkeypatch.setattr(warrant_scorecard, "merged_agent_prs",
                        lambda days: {"widget": {1: {"producer_agent": "bug-fixer",
                                                      "producer_model": "m",
                                                      "merged_at": "2026-01-01T00:00:00Z"}}})
    monkeypatch.setattr(
        warrant_scorecard.GA, "installed_app",
        lambda: warrant_scorecard.GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))

    ledger = RevocationLedger()

    def _check(repo_slug, verb):
        assert repo_slug == "convivy/widget"
        assert verb == "read"
    monkeypatch.setattr(warrant_scorecard.GA, "mint_token",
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

    monkeypatch.setattr(warrant_scorecard.subprocess, "run", fake_run)
    rows = warrant_scorecard.harvest(90)
    assert rows == []
    assert captured, "gh must have been called with the minted token's environment"


def test_a_mint_failure_runs_no_gh_process_for_that_repo(
        warrant_scorecard, monkeypatch, capsys):
    """A repo whose token cannot be minted is never queried: `find_reverts`'s
    own `gh` call must not run, and the failure is named on stderr rather
    than silently dropping the repo's reverts from the harvest."""
    monkeypatch.setattr(warrant_scorecard, "merged_agent_prs",
                        lambda days: {"widget": {1: {"producer_agent": "bug-fixer",
                                                      "producer_model": "m",
                                                      "merged_at": "2026-01-01T00:00:00Z"}}})

    class _FailingReadTokenEnv:
        def __init__(self, repo_slug):
            pass

        def __enter__(self):
            raise warrant_scorecard.GA.Unreadable("no App key configured at .../app.pem")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(warrant_scorecard.GA, "read_token_env", _FailingReadTokenEnv)
    calls = []
    monkeypatch.setattr(warrant_scorecard.subprocess, "run",
                        lambda *a, **k: calls.append((a, k)))

    rows = warrant_scorecard.harvest(90)
    assert rows == []
    assert calls == [], "a mint failure must never fall back to running gh"
    err = capsys.readouterr().err
    assert "cannot mint a GitHub token for widget" in err
    assert "no App key configured" in err


# --- main() records warrant-report.json in the Archives (E39, CQ·642) ------


def _main_args(warrant_scorecard, monkeypatch, tmp_path, argv):
    ws = warrant_scorecard
    monkeypatch.setattr(ws, "harvest", lambda days: [])
    monkeypatch.setattr(ws, "merged_agent_prs", lambda days: {})
    monkeypatch.setattr(ws, "LEDGER_PATH", tmp_path / "warrant.jsonl")
    monkeypatch.setattr(ws, "REPORT_PATH", tmp_path / "warrant-report.json")
    monkeypatch.setattr(ws.sys, "argv", argv)
    return ws


def test_main_posts_the_warrant_report_to_the_archives(warrant_scorecard, monkeypatch, tmp_path):
    ws = _main_args(warrant_scorecard, monkeypatch, tmp_path, ["warrant-scorecard"])
    monkeypatch.setenv(ws.signal_client.TOKEN_ENV, "t")

    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data)
        return _CreatedResp()

    monkeypatch.setattr(ws.signal_client.urllib.request, "urlopen", fake_urlopen)

    assert ws.main() == 0
    on_disk = (tmp_path / "warrant-report.json").read_text()
    body = seen["body"]
    assert body["kind"] == "warrant-report"
    assert body["product"] == "platform"
    assert body["stream"] == "warrant-scorecard"
    assert body["content"] == on_disk
    assert body["meta"]["job"] == "warrant-scorecard"
    assert body["meta"]["generated_at"] == json.loads(on_disk)["generated_at"]


def test_no_write_mode_posts_nothing(warrant_scorecard, monkeypatch, tmp_path):
    """`--no-write` produced no report, so nothing is recorded either."""
    ws = _main_args(warrant_scorecard, monkeypatch, tmp_path,
                    ["warrant-scorecard", "--no-write"])
    posted = []
    monkeypatch.setattr(ws.signal_client, "post_report_snapshot",
                        lambda *a, **k: posted.append(a) or "created")

    assert ws.main() == 0
    assert posted == []
    assert not (tmp_path / "warrant-report.json").exists()


def test_report_file_still_written_when_the_post_fails(warrant_scorecard, monkeypatch, tmp_path):
    ws = _main_args(warrant_scorecard, monkeypatch, tmp_path, ["warrant-scorecard"])
    monkeypatch.setattr(ws.signal_client, "post_report_snapshot", lambda *a, **k: "error:boom")

    assert ws.main() == 0
    assert (tmp_path / "warrant-report.json").exists()
