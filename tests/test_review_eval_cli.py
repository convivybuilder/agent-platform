"""bin/review-eval — the review-replay eval harness's CLI wiring
(agent-platform#807).

Exercises argument parsing and subcommand wiring end to end against an EMPTY
or synthetic corpus, so nothing here reaches `agentctl`, `gh`, `claude`, or
the gateway — the underlying dispatch/scoring logic (real subprocess calls
injected as stubs) is covered in tests/test_review_eval_replay.py and
tests/test_review_eval_scoring.py instead. The one exception is
`_anthropic_judge_call` itself (below): it lives in this module, so its own
`subprocess.run` call is stubbed here rather than in one of those files.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mint_token_lifecycle import RevocationLedger


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True,
    )


def test_corpus_build_on_an_empty_runs_root_writes_an_empty_corpus(
        review_eval_cli, tmp_path):
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    out = tmp_path / "corpus.json"
    rc = review_eval_cli.main(["corpus", "build", "--runs-root", str(runs_root),
                               "--seed", "1", "--out", str(out)])
    assert rc == 0
    data = json.loads(out.read_text())
    assert data["confirmed"] == [] and data["clean"] == []


def test_estimate_reports_no_pinned_pricing_for_an_unknown_model(
        review_eval_cli, tmp_path, capsys):
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"confirmed": [], "clean": []}))
    rc = review_eval_cli.main(["estimate", "--corpus", str(corpus),
                               "--models", "deepseek", "--runs-root", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "deepseek" in out and "cache miss" in out


def test_estimate_prices_from_the_real_gateway_config(review_eval_cli, tmp_path, capsys):
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps(
        {"confirmed": [{"tokens_in": 10_000_000, "tokens_out": 500_000}], "clean": []}))
    rc = review_eval_cli.main(["estimate", "--corpus", str(corpus),
                               "--models", "deepseek", "--runs-root", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "$0.00" not in out.splitlines()[0]  # non-trivial corpus prices non-zero


def test_replay_run_on_an_empty_corpus_dispatches_nothing(
        review_eval_cli, tmp_path, capsys, monkeypatch):
    # deepseek must be enabled for this corpus-emptiness test to isolate what
    # it means to test (CQ·669, E34): with no model-providers record, an
    # explicit --models deepseek is refused before dispatch (see
    # test_replay_run_refuses_an_explicitly_requested_disabled_model_arm
    # below), which would otherwise mask the "nothing to dispatch" behaviour
    # this test actually pins.
    record = tmp_path / "model-providers"
    record.write_text("deepseek\tprobe-operator\t2026-11-10T05:22:11Z\n")
    monkeypatch.setattr(review_eval_cli.MP, "_RECORD_PATH", record)
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"confirmed": [], "clean": [], "seed": 0}))
    results_dir = tmp_path / "results"
    rc = review_eval_cli.main(["replay", "run", "--corpus", str(corpus),
                               "--models", "deepseek", "--results-dir", str(results_dir)])
    assert rc == 0
    assert list(results_dir.glob("*.json")) == []


def test_replay_run_rejects_an_unknown_model_arm(review_eval_cli, tmp_path, capsys):
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"confirmed": [], "clean": [], "seed": 0}))
    rc = review_eval_cli.main(["replay", "run", "--corpus", str(corpus),
                               "--models", "not-a-real-model",
                               "--results-dir", str(tmp_path / "results")])
    assert rc == 2
    assert "unknown model arm" in capsys.readouterr().err


def test_replay_run_refuses_an_explicitly_requested_disabled_model_arm(
        review_eval_cli, tmp_path, capsys, monkeypatch):
    """CQ·669 (E34): naming a disabled provider's model with --models is a
    request for exactly that model, so it is refused outright rather than
    silently skipped — and nothing is dispatched (RER.run_batch is stubbed
    to prove it is never called)."""
    monkeypatch.setattr(review_eval_cli.MP, "_RECORD_PATH", tmp_path / "no-such-record")
    calls = []
    monkeypatch.setattr(review_eval_cli.RER, "run_batch",
                        lambda *a, **k: calls.append((a, k)))
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"confirmed": [], "clean": [], "seed": 0}))
    rc = review_eval_cli.main(["replay", "run", "--corpus", str(corpus),
                               "--models", "deepseek",
                               "--results-dir", str(tmp_path / "results")])
    assert rc == 2
    assert calls == []
    err = capsys.readouterr().err
    assert "deepseek" in err and "provider deepseek" in err


def test_replay_run_default_skips_a_disabled_gateway_arm_with_a_note(
        review_eval_cli, tmp_path, capsys, monkeypatch):
    """CQ·669 (E34): a default run (no --models) replays every STANDARD_ARMS
    entry; one disabled gateway provider is skipped with a note rather than
    refusing the whole replay, so the other arms still run."""
    monkeypatch.setattr(review_eval_cli.MP, "_RECORD_PATH", tmp_path / "no-such-record")
    seen_arms = []
    monkeypatch.setattr(review_eval_cli.RER, "run_batch",
                        lambda entries, arms, **k: seen_arms.extend(arms))
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"confirmed": [], "clean": [], "seed": 0}))
    rc = review_eval_cli.main(["replay", "run", "--corpus", str(corpus),
                               "--results-dir", str(tmp_path / "results")])
    assert rc == 0
    seen_keys = {arm.key for arm in seen_arms}
    assert "deepseek" not in seen_keys  # the disabled gateway arm is skipped
    assert "haiku" in seen_keys  # an Anthropic arm still runs
    err = capsys.readouterr().err
    assert "skipping arm deepseek" in err


def test_score_combines_confirmed_and_clean_into_a_total(
        review_eval_cli, tmp_path, capsys, monkeypatch):
    """A non-empty corpus with one confirmed and one clean entry, both
    replayed by the same model — the judge/match/diff calls are stubbed, so
    this never reaches `claude`/`git`, but it exercises the real
    confirmed/clean/total aggregation `cmd_score` does around them."""
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({
        "confirmed": [{"entry_id": "c1", "repo": "agent-platform", "pr": "1",
                       "role": "reviewer", "sha": "a" * 40,
                       "answer_key": ["synthetic key finding"]}],
        "clean": [{"entry_id": "e1", "repo": "agent-platform", "pr": "2",
                  "role": "reviewer", "sha": "b" * 40, "answer_key": []}],
    }))
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "c1__deepseek.json").write_text(json.dumps(
        {"entry_id": "c1", "model_key": "deepseek", "verdict": "REQUEST_CHANGES",
         "body": "synthetic review body", "usd": 0.01, "tokens_in": 10, "tokens_out": 5}))
    (results_dir / "e1__deepseek.json").write_text(json.dumps(
        {"entry_id": "e1", "model_key": "deepseek", "verdict": "APPROVE",
         "body": "synthetic review body", "usd": 0.02, "tokens_in": 10, "tokens_out": 5}))

    monkeypatch.setattr(review_eval_cli, "_diff_for_entry", lambda entry, repo_root: "synthetic diff")
    monkeypatch.setattr("review_eval_corpus.default_finding_extractor",
                        lambda body: ["synthetic key finding"])
    monkeypatch.setattr(review_eval_cli, "_match_fn",
                        lambda candidate, key: (0, "stub match") if key else (None, "no key"))
    monkeypatch.setattr(review_eval_cli, "_judge_fn",
                        lambda finding, diff: (True, "stub judged real"))

    out = tmp_path / "report.json"
    rc = review_eval_cli.main(["score", "--corpus", str(corpus), "--results-dir",
                               str(results_dir), "--out", str(out)])
    assert rc == 0
    payload = json.loads(out.read_text())

    confirmed_model = payload["confirmed"]["models"][0]
    assert confirmed_model["recall_confirmed"] == 1.0  # the one key item matched
    assert confirmed_model["verdict_agreement_rate"] == 1.0  # REQUEST_CHANGES == REQUEST_CHANGES

    clean_model = payload["clean"]["models"][0]
    assert clean_model["recall_confirmed"] is None  # no key on a clean round
    assert clean_model["judged_real_extra"] == 1  # the clean round's candidate finding, judged
    assert clean_model["verdict_agreement_rate"] == 1.0  # APPROVE == APPROVE

    total_model = payload["total"]["models"][0]
    assert total_model["runs_total"] == 2
    assert total_model["judged_real_extra"] == 1


def test_diff_for_entry_covers_every_commit_since_the_prs_base(review_eval_cli, tmp_path):
    """Round-1 review (agent-platform#813): `git show <sha>` shows only that one
    commit. A PR with two commits by the review round under test must still
    surface BOTH in the diff a judge reads — not only the second."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    _git(repo, "checkout", "-b", "feature")
    (repo / "first.txt").write_text("first commit's file\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "first commit")
    (repo / "second.txt").write_text("second commit's file\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "second commit")
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                        capture_output=True, text=True, check=True).stdout.strip()

    diff = review_eval_cli._diff_for_entry({"sha": sha}, repo_root=repo)

    assert "first.txt" in diff, "the diff must include the earlier commit's change"
    assert "second.txt" in diff, "the diff must include the entry's own commit's change"
    assert "base.txt" not in diff, "the diff must not reach past the PR's base"


def test_diff_for_entry_prefers_origin_main_when_present(review_eval_cli, tmp_path):
    """A full clone (what `replay score`'s `--repo-root-base` points at)
    carries a remote-tracking `origin/main`, not just a local `main` — the
    primary path, exercised here with an actual clone rather than the
    no-origin fallback the previous test exercises."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    (origin / "base.txt").write_text("base\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "base")

    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(origin), str(repo)],
                   check=True, capture_output=True)
    _git(repo, "checkout", "-b", "feature")
    (repo / "change.txt").write_text("change\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "change")
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                        capture_output=True, text=True, check=True).stdout.strip()

    diff = review_eval_cli._diff_for_entry({"sha": sha}, repo_root=repo)

    assert "change.txt" in diff
    assert "base.txt" not in diff


def test_diff_for_entry_on_an_unresolvable_sha_returns_empty(review_eval_cli, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    diff = review_eval_cli._diff_for_entry({"sha": "f" * 40}, repo_root=repo)

    assert diff == ""


def test_score_on_empty_results_writes_an_empty_report(review_eval_cli, tmp_path, capsys):
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"confirmed": [], "clean": []}))
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    out = tmp_path / "report.json"
    rc = review_eval_cli.main(["score", "--corpus", str(corpus),
                               "--results-dir", str(results_dir), "--out", str(out)])
    assert rc == 0
    assert json.loads(out.read_text()) == {
        "confirmed": {"models": []}, "clean": {"models": []}, "total": {"models": []}}
    audit = tmp_path / "report-audit-sample.json"
    assert json.loads(audit.read_text()) == {"judged_real": [], "judged_false": []}


@pytest.mark.rich_registry
def test_merged_head_via_gh_uses_the_registered_owner_for_homebrew_tap(
        review_eval_cli, monkeypatch):
    """Round-1 review (PR #881, comment 6150937461): `_merged_head_via_gh`
    built `slug = repo if "/" in repo else f"convivy/{repo}"` directly — the
    same pattern the PR centralizes everywhere else, and an 8th occurrence its
    "seven sites... now share one function" claim missed. `corpus build`
    resolves a past review round's merged head through this, and a
    brewcask-tap round would otherwise query convivy/brewcask-tap (wrong
    owner), silently dropping that round from corpus eligibility. Fails
    against a build that still reads `f"convivy/{repo}"` literally."""
    import subprocess

    head_oid = "a" * 40
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"state": "MERGED", "headRefOid": head_oid}))

    monkeypatch.setattr(review_eval_cli.subprocess, "run", fake_run)

    merged_head = review_eval_cli._make_merged_head_via_gh(lambda repo_slug: {})
    head = merged_head("brewcask-tap", "1")

    assert head == head_oid
    assert calls and "--repo" in calls[0]
    repo_arg = calls[0][calls[0].index("--repo") + 1]
    assert repo_arg == "caskforge/brewcask-tap", (
        f"_merged_head_via_gh must query caskforge/brewcask-tap, "
        f"not {repo_arg!r}")


def test_merged_head_via_gh_a_mint_failure_runs_no_gh_process(
        review_eval_cli, monkeypatch):
    """A repo whose token cannot be minted is never queried: the `gh pr
    view` call must not run, and the failure is named on stderr rather than
    silently resolving to 'not merged'."""
    calls = []
    monkeypatch.setattr(review_eval_cli.subprocess, "run",
                        lambda *a, **k: calls.append((a, k)))

    def failing_env_for(repo_slug):
        raise review_eval_cli.GA.Unreadable("no App key configured at .../app.pem")

    merged_head = review_eval_cli._make_merged_head_via_gh(failing_env_for)
    head = merged_head("widget", "1")

    assert head is None
    assert calls == [], "a mint failure must never fall back to running gh"


def test_merged_head_via_gh_threads_the_minted_tokens_env_into_the_gh_call(
        review_eval_cli, monkeypatch):
    """Drives the real `GA.read_token_pool` (only `GA.installed_app` and
    `GA.mint_token` are stubbed — `GA.gh_env` runs for real): the minted
    token lands in `GH_TOKEN`, and `GH_CONFIG_DIR` is an empty, throwaway
    directory, on the `gh pr view` call.

    The stubbed `mint_token` revokes its token the instant the `with` block
    that yielded it exits; `fake_run` asserts the token it was handed is
    still live, catching a `gh` call that ran after that block had already
    closed (PR #1254's `publish_scan` shape)."""
    monkeypatch.setattr(
        review_eval_cli.GA, "installed_app",
        lambda: review_eval_cli.GA.InstalledApp(
            app_id="1", key_path=Path("/dev/null"), slug=None))

    ledger = RevocationLedger()

    def _check(repo_slug, verb):
        assert repo_slug == "convivy/widget"
        assert verb == "read"
    monkeypatch.setattr(review_eval_cli.GA, "mint_token",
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
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"state": "MERGED", "headRefOid": "a" * 40}))

    monkeypatch.setattr(review_eval_cli.subprocess, "run", fake_run)

    with review_eval_cli.GA.read_token_pool() as gh_env_for:
        merged_head = review_eval_cli._make_merged_head_via_gh(gh_env_for)
        head = merged_head("widget", "1")

    assert head == "a" * 40
    assert captured, "gh must have been called with the minted token's environment"


def test_anthropic_judge_call_routes_its_env_through_the_credential_guard(
        review_eval_cli, monkeypatch):
    """CQ·418 round 4: this bare `claude -p` launch passed no `env=` at all, which
    carries the operator's git/gh credential helpers straight through — the same
    class `dispatch_env()` already closes for every other launch site. The test
    fails against 9ae129c0 (no `env=` kwarg reaches `subprocess.run` at all, so
    `calls[0]["env"]` is `None` and every assertion below raises)."""
    import subprocess

    monkeypatch.setenv("GH_TOKEN", "ghp_secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    # DE.dispatch_env()'s own git-identity probe (sixth gap, its docstring) is a
    # real `subprocess.run` call too — unmocked, it would be counted as a second
    # call below, against `fake_run`'s own `len(calls) == 1` contract. `True`
    # matches this test's real environment.
    monkeypatch.setattr(review_eval_cli.DE, "_git_identity_resolves", lambda env, cwd: True)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append({"argv": argv, "env": kwargs.get("env")})
        return subprocess.CompletedProcess(argv, 0, stdout='{"result": "{\\"ok\\": true}"}')

    monkeypatch.setattr(review_eval_cli.subprocess, "run", fake_run)

    result = review_eval_cli._anthropic_judge_call("prompt", model="sonnet")

    assert result == {"ok": True}
    assert len(calls) == 1
    env = calls[0]["env"]
    assert env is not None
    assert os.path.isdir(env["GH_CONFIG_DIR"])
    assert list(Path(env["GH_CONFIG_DIR"]).iterdir()) == []
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_CONFIG_SYSTEM"] == "/dev/null"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "GH_TOKEN" not in env
    assert "GITHUB_TOKEN" not in env
