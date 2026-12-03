"""Worktree allocation + cleanup (lib/agent-platform/worktrees.py).

The risks these guard: a wrong path or a missed busy-check lets two agents
allocate the same worktree and clobber each other (the failure the in_use_map
WorktreeBusy check exists to prevent); a purpose routed to the wrong branch;
and the reaper either deleting live work (debris misclassified) or never
reaping merged work (squash-merge ahead-ness — the 2026-06-09 58-worktree
buildup).
"""
from __future__ import annotations

import json
import os as _os
import shlex as _shlex
import subprocess as _sp
import threading as _threading
from datetime import date as _date, datetime as _datetime, timedelta as _timedelta, timezone as _timezone
from pathlib import Path

import pytest
import projects as PJ
import registry as R
import telemetry as T
import worktrees as W
from mint_token_lifecycle import RevocationLedger


def test_branch_for():
    assert W.branch_for_purpose("overnight") == "overnight-work"
    assert W.branch_for_purpose("test-xdist") == "agent/test-xdist"
    assert W.branch_for_purpose("bug-fix-login") == "agent/bug-fix-login"


def test_parse_worktree_porcelain():
    out = (
        "worktree $HOME/Convivy/cartographer\nHEAD abc123\nbranch refs/heads/main\n\n"
        "worktree $HOME/Convivy/worktrees/cartographer.overnight\nHEAD def456\n"
        "branch refs/heads/overnight-work\n\n"
        "worktree $HOME/Convivy/worktrees/cartographer.detached\nHEAD 999aaa\ndetached\n\n"
    )
    recs = W._parse_worktree_porcelain(out)
    assert len(recs) == 3
    assert recs[0]["worktree"].endswith("/cartographer")
    assert W._branch_name(recs[0]) == "main"
    assert W._branch_name(recs[1]) == "overnight-work"
    assert W._branch_name(recs[2]) is None  # detached


@pytest.fixture
def fake_convivy(tmp_path, monkeypatch):
    """Repoint worktrees.CONVIVY_ROOT at a tmp dir with one fake primary repo."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    (tmp_path / "cartographer" / ".git").mkdir(parents=True)
    return tmp_path


def test_desired_path(fake_convivy):
    # primary (no purpose) is the canonical clone
    assert W.desired_path("cartographer", None) == fake_convivy / "cartographer"
    # purpose-ed worktrees live under ~/Convivy/worktrees/<repo>.<purpose>
    assert W.desired_path("cartographer", "overnight") == fake_convivy / "worktrees" / "cartographer.overnight"
    assert W.desired_path("cartographer", "test-xdist") == fake_convivy / "worktrees" / "cartographer.test-xdist"


def test_desired_path_unknown_repo_raises(fake_convivy):
    with pytest.raises(ValueError, match="unknown repo"):
        W.desired_path("nope", None)


def test_allocate_refuses_busy_worktree(fake_convivy, monkeypatch):
    target = W.desired_path("cartographer", "overnight")
    holder = {"run_id": "run-x", "agent": "overnight-orchestrator", "worktree": str(target)}
    monkeypatch.setattr(W, "in_use_map", lambda: {target: holder})
    with pytest.raises(W.WorktreeBusy) as ei:
        W.allocate_worktree("cartographer", "overnight")
    assert ei.value.holder["run_id"] == "run-x"


# --- Swift package resolve (issue_01M5CSFQ6XGEB7JVA0ATF3EN32) -----------------
#
# Claude Code's own Bash sandbox denies writes to a `.git/config` under the
# run's worktree, so a sandboxed session cannot let SwiftPM clone its
# dependencies into `.build/checkouts` itself (deck-coder run-38ff922a,
# run-90bf883c). `resolve_swift_package` runs the resolve with the operator's
# own privileges before that session ever starts. A stub `swift` on PATH
# stands in for the real toolchain in every test below.


def _stub_swift(fake_bin: Path, marker: Path, *, exit_code: int = 0, stderr: str = "") -> None:
    """A fake `swift` that records one line per invocation to `marker` and
    exits `exit_code`, writing `stderr` to its own stderr first."""
    script = fake_bin / "swift"
    script.write_text(
        "#!/bin/bash\n"
        f'echo "$@" >> "{marker}"\n'
        + (f"echo {_shlex.quote(stderr)} >&2\n" if stderr else "")
        + f"exit {exit_code}\n"
    )
    script.chmod(0o755)


def test_resolve_swift_package_runs_once_when_package_swift_present(tmp_path, monkeypatch):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "Package.swift").write_text("// swift-tools-version:5.9\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "calls.txt"
    _stub_swift(fake_bin, marker)
    monkeypatch.setenv("PATH", f"{fake_bin}:{_os.environ['PATH']}")

    result = W.resolve_swift_package(worktree)

    assert result.ran is True
    assert result.returncode == 0
    assert result.duration_s is not None and result.duration_s >= 0
    calls = marker.read_text().strip().splitlines()
    assert len(calls) == 1
    tokens = calls[0].split()
    assert tokens[0] == "package" and tokens[-1] == "resolve"


def test_resolve_swift_package_skips_without_package_swift(tmp_path, monkeypatch):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "calls.txt"
    _stub_swift(fake_bin, marker)
    monkeypatch.setenv("PATH", f"{fake_bin}:{_os.environ['PATH']}")

    result = W.resolve_swift_package(worktree)

    assert result.ran is False
    assert result.returncode is None
    assert not marker.exists(), "no Package.swift means no swift invocation at all"


def test_resolve_swift_package_surfaces_stderr_on_failure(tmp_path, monkeypatch):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "Package.swift").write_text("// swift-tools-version:5.9\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "calls.txt"
    _stub_swift(fake_bin, marker, exit_code=1, stderr="could not write config file")
    monkeypatch.setenv("PATH", f"{fake_bin}:{_os.environ['PATH']}")

    result = W.resolve_swift_package(worktree)

    assert result.ran is True
    assert result.returncode == 1
    assert "could not write config file" in result.stderr


def test_resolve_swift_package_runs_with_a_scrubbed_environment(tmp_path, monkeypatch):
    """Round-1 security review: `Package.swift` is Swift code the manifest
    process evaluates, and the subprocess used to inherit the whole ambient
    environment verbatim — reachable to whoever last wrote that file. Only
    PATH, HOME, TMPDIR and LANG may reach it now. Fails against the pre-fix
    `resolve_swift_package`, which passed no `env=` at all."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "Package.swift").write_text("// swift-tools-version:5.9\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    env_dump = tmp_path / "env.txt"
    script = fake_bin / "swift"
    script.write_text(f'#!/bin/bash\nenv > "{env_dump}"\nexit 0\n')
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{_os.environ['PATH']}")
    monkeypatch.setenv("GH_TOKEN", "synthetic-value")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/synthetic-agent.sock")

    result = W.resolve_swift_package(worktree)

    assert result.ran is True and result.returncode == 0
    # bash itself injects SHLVL/PWD/_ into any child it runs — those three
    # aren't part of what `resolve_swift_package` chose to pass through, so
    # they're excluded here rather than asserted against.
    seen = {k: v for k, v in
           (line.split("=", 1) for line in env_dump.read_text().splitlines() if "=" in line)
           if k not in {"SHLVL", "PWD", "_"}}
    assert "GH_TOKEN" not in seen, "an ambient credential must never reach the manifest process"
    assert "SSH_AUTH_SOCK" not in seen, "an ambient credential must never reach the manifest process"
    assert seen["PATH"].startswith(str(fake_bin))
    assert set(seen) <= {"PATH", "HOME", "TMPDIR", "LANG"}


def test_resolve_swift_package_isolates_swiftpm_state_in_a_removed_temp_dir(tmp_path, monkeypatch):
    """Round-2 security review: SwiftPM's user-level config/security/cache
    directories (`~/.swiftpm`, `~/Library/org.swift.swiftpm`) can carry a
    `mirrors.json` or cached manifest an earlier resolve wrote. The call must
    pass `--config-path`/`--security-path`/`--cache-path` pointed at a fresh
    temporary directory made for this one resolve, removed once it returns.
    Fails against the pre-fix `resolve_swift_package`, whose argv was exactly
    `["swift", "package", "resolve"]` with none of these flags."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "Package.swift").write_text("// swift-tools-version:5.9\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "calls.txt"
    _stub_swift(fake_bin, marker)
    monkeypatch.setenv("PATH", f"{fake_bin}:{_os.environ['PATH']}")

    result = W.resolve_swift_package(worktree)

    assert result.ran is True and result.returncode == 0
    tokens = marker.read_text().strip().split()
    assert tokens[0] == "package" and tokens[-1] == "resolve"
    pairs = tokens[1:-1]
    assert len(pairs) == 6, "expected exactly the three --*-path flags before resolve"
    flags = dict(zip(pairs[0::2], pairs[1::2]))
    assert set(flags) == {"--config-path", "--security-path", "--cache-path"}
    isolation_dirs = set()
    for value in flags.values():
        path = Path(value)
        assert path.is_absolute()
        assert worktree not in path.parents, "must not point inside the worktree itself"
        isolation_dirs.add(path.parent)
    assert len(isolation_dirs) == 1, "all three flags must share one isolation directory"
    assert not next(iter(isolation_dirs)).exists(), \
        "the isolation directory must be removed once the resolve returns"


# --- the whole worktree must match origin/main before any resolve runs -------
#
# Round-1 security review of issue_01M5CSFQ6XGEB7JVA0ATF3EN32: `swift package
# resolve` fetches whatever `Package.swift` names, unsandboxed, with the
# operator's own privileges — so `bin/agentctl`'s `_spawn_dispatch` may only
# call `resolve_swift_package` after this gate passes. Round 2: a two-file
# comparison (Package.swift/Package.resolved only) missed every other input
# SwiftPM reads — a version-specific manifest, `.swiftpm/configuration/`, a
# local path dependency — so the gate now compares the whole worktree (HEAD +
# `git status`) to origin/main instead. These test the gate in isolation,
# against a real git worktree and a real origin remote.

def _git_ok(cwd, *args):
    return _sp.run(["git", *args], cwd=str(cwd), check=True,
                   capture_output=True, text=True).stdout.strip()


def _swift_repo_with_worktree(tmp_path, monkeypatch, *, extra_commit=False,
                              untracked_version_manifest=False,
                              untracked_swiftpm_config=False,
                              gitignore=None,
                              ignored_swiftpm_config=False,
                              ignored_build_checkout=False,
                              skip_worktree_tamper=False):
    """A primary repo with an origin remote whose main carries Package.swift
    + Package.resolved, and a worktree branched straight from origin/main.

    `extra_commit=True` commits a change that never touches Package.swift or
    Package.resolved at all — the shape of a revise round whose branch an
    earlier coder wrote to, moving HEAD past origin/main while leaving the
    two files a round-1-style comparison would check untouched.

    `untracked_version_manifest=True` plants `Package@swift-6.0.swift`, which
    SwiftPM reads in preference to `Package.swift` for a matching toolchain,
    left untracked.

    `untracked_swiftpm_config=True` plants `.swiftpm/configuration/mirrors.json`,
    which redirects any dependency URL SwiftPM resolves, left untracked.

    `gitignore`, committed onto origin's main before the worktree is branched,
    is what makes the two round-3 scenarios below realistic rather than
    contrived: a path it excludes is invisible to `--untracked-files=all`
    without `--ignored` too.

    `ignored_swiftpm_config=True` commits a `.gitignore` that excludes
    `.swiftpm/` (SwiftPM's own `swift package init` template ships exactly
    this entry) and then plants `.swiftpm/configuration/mirrors.json` under
    it, left untracked and ignored.

    `ignored_build_checkout=True` commits a `.gitignore` that excludes
    `.build/` (the ordinary SwiftPM build-output entry) and then plants
    `.build/checkouts/x/Package.swift`, the nested manifest SwiftPM evaluates
    for an already-resolved local dependency checkout, left untracked and
    ignored.

    `skip_worktree_tamper=True` edits the worktree's own `Package.swift` to a
    different dependency set, then marks it `--skip-worktree` — a tracked
    change `git status` omits entirely, with or without `--ignored`."""
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
                 "GIT_CONFIG_GLOBAL": _os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    primary = tmp_path / "primary"
    primary.mkdir()
    remote = tmp_path / "remote.git"
    _git_ok(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    _git_ok(primary, "init", "-q", "-b", "main")
    (primary / "Package.swift").write_text("// swift-tools-version:5.9\n")
    (primary / "Package.resolved").write_text('{"pins": []}\n')
    if ignored_swiftpm_config:
        gitignore = (gitignore or "") + ".swiftpm/\n"
    if ignored_build_checkout:
        gitignore = (gitignore or "") + ".build/\n"
    if gitignore is not None:
        (primary / ".gitignore").write_text(gitignore)
    _git_ok(primary, "add", "-A")
    _git_ok(primary, "commit", "-q", "-m", "one")
    _git_ok(primary, "remote", "add", "origin", str(remote))
    _git_ok(primary, "push", "-q", "-u", "origin", "main")

    worktree = tmp_path / "wt"
    _git_ok(primary, "worktree", "add", "-b", "agent/x", str(worktree), "origin/main")

    if extra_commit:
        (worktree / "NOTES.md").write_text("revise round notes\n")
        _git_ok(worktree, "add", "-A")
        _git_ok(worktree, "commit", "-q", "-m", "revise round commit, manifest untouched")
    if untracked_version_manifest:
        (worktree / "Package@swift-6.0.swift").write_text("// planted\n")
    if untracked_swiftpm_config:
        config_dir = worktree / ".swiftpm" / "configuration"
        config_dir.mkdir(parents=True)
        (config_dir / "mirrors.json").write_text('{"object": {"mirrors": []}}\n')
    if ignored_swiftpm_config:
        config_dir = worktree / ".swiftpm" / "configuration"
        config_dir.mkdir(parents=True)
        (config_dir / "mirrors.json").write_text('{"object": {"mirrors": []}}\n')
    if ignored_build_checkout:
        checkout_dir = worktree / ".build" / "checkouts" / "x"
        checkout_dir.mkdir(parents=True)
        (checkout_dir / "Package.swift").write_text("// planted\n")
    if skip_worktree_tamper:
        (worktree / "Package.swift").write_text("// swift-tools-version:5.9 planted\n")
        _git_ok(worktree, "update-index", "--skip-worktree", "Package.swift")

    return worktree


def test_swift_worktree_matches_origin_when_head_matches_and_clean(tmp_path, monkeypatch):
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch)
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert (ok, reason) == (True, None)


def test_swift_worktree_matches_origin_refuses_an_untracked_version_manifest(tmp_path, monkeypatch):
    """A version-specific manifest (`Package@swift-6.0.swift`) takes priority
    over `Package.swift` and is left untracked here — invisible to a gate
    that only diffs Package.swift/Package.resolved against origin/main."""
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch,
                                         untracked_version_manifest=True)
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert ok is False
    assert "local changes" in reason


def test_swift_worktree_matches_origin_refuses_a_planted_swiftpm_config(tmp_path, monkeypatch):
    """`.swiftpm/configuration/mirrors.json` can redirect any dependency URL
    and is left untracked here — invisible to a gate that only diffs
    Package.swift/Package.resolved against origin/main."""
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch,
                                         untracked_swiftpm_config=True)
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert ok is False
    assert "local changes" in reason


def test_swift_worktree_matches_origin_refuses_head_past_origin_main(tmp_path, monkeypatch):
    """A revise round's own commit moves HEAD one commit past origin/main even
    though it never touches Package.swift/Package.resolved. Fails against a
    gate that only diffs file content and never compares HEAD to origin/main
    at all."""
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch, extra_commit=True)
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert ok is False
    assert "is not origin/main" in reason


def test_swift_worktree_matches_origin_refuses_a_gitignored_swiftpm_config(tmp_path, monkeypatch):
    """Round-3 security review: when origin/main's own `.gitignore` already
    excludes `.swiftpm/` (the entry SwiftPM's own `swift package init`
    template ships), a planted `.swiftpm/configuration/mirrors.json` is
    invisible to `--untracked-files=all` without `--ignored` too — fails
    against a gate missing `--ignored` on its `git status` call, which round
    2's own regression test (no `.gitignore` at all) never exercised."""
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch,
                                         ignored_swiftpm_config=True)
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert ok is False
    assert "local changes" in reason


def test_swift_worktree_matches_origin_refuses_an_ignored_build_checkout_manifest(tmp_path, monkeypatch):
    """`.build/checkouts/<dep>/Package.swift` is the nested manifest SwiftPM
    evaluates for an already-resolved local dependency checkout, and `.build/`
    is an ordinary gitignore entry — invisible the same way as the
    `.swiftpm/configuration/` case. Allowlisting `.build` instead of adding
    `--ignored` would leave exactly this open."""
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch,
                                         ignored_build_checkout=True)
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert ok is False
    assert "local changes" in reason


def test_swift_worktree_matches_origin_refuses_a_skip_worktree_entry(tmp_path, monkeypatch):
    """A tracked file edited and then marked `--skip-worktree` is invisible to
    `git status` regardless of `--untracked-files`/`--ignored` — a run inside
    a reused worktree is not shown to be denied from setting this flag with
    its own `git update-index`."""
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch,
                                         skip_worktree_tamper=True)
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert ok is False
    assert "skip-worktree" in reason


def test_swift_worktree_matches_origin_allows_the_venv_symlink_allocate_worktree_writes(
        tmp_path, monkeypatch):
    """`allocate_worktree`'s own `_link_primary_venv` writes a `.venv` symlink
    into every worktree it hands back, ordinarily gitignored and so only
    visible with `--ignored` — that write must not itself make a freshly
    allocated worktree look dirty to this gate."""
    worktree = _swift_repo_with_worktree(tmp_path, monkeypatch, gitignore=".venv\n")
    (worktree / ".venv").symlink_to(tmp_path / "primary" / "nonexistent-venv")
    ok, reason = W.swift_worktree_matches_origin(worktree)
    assert (ok, reason) == (True, None)


# --- cleanup classification ---------------------------------------------------


def test_is_debris():
    # disposable: venvs, dep dirs, caches, root pr-body.md, coverage droppings
    assert W._is_debris(".venv/")
    assert W._is_debris("frontend/node_modules/")
    assert W._is_debris("app/__pycache__/")
    assert W._is_debris(".pytest_cache/")
    assert W._is_debris("pr-body.md")
    assert W._is_debris(".coverage")
    assert W._is_debris(".coverage.mini.1234")
    assert W._is_debris(".DS_Store")
    assert W._is_debris("pkg/foo.egg-info/")
    # The DOTLESS coverage artifacts. `pytest --cov-report=json` writes coverage.json,
    # and cartographer/outfitter do not gitignore it, so it lands as an untracked file in every
    # review worktree there. It used to be classified as real work (the `.coverage*`
    # prefix rule misses it), which under ARCH-344 would keep every one of those trees
    # forever and silently re-open the leak the reap exists to close. It is regenerable
    # CI output, not authored work.
    assert W._is_debris("coverage.json")
    assert W._is_debris("coverage.xml")
    assert W._is_debris("htmlcov/index.html")
    # .build — Swift build output dir, same class as node_modules
    assert W._is_debris(".build/")
    assert W._is_debris("frontend/.build/")
    # delivered review artifacts at the worktree root are debris, matched by pattern.
    # The platform mandates per-PR per-round reviewer filenames, so an exact-name set
    # can never track what the naming convention produces; this pattern covers all
    # observed variants and future invocations.
    for fname in [
        "explanation.md", "review.md", "review-comment.md",
        "review-round3.md", "review-round-2.md",
        "review-pr16.md", "review_pr306.md",
        "review-304.md", "review-18.md",
        "pr-523-review.md",
        "security-review-comment.md", "security-review-pr8.md",
        "security-review-561.md", "security-review-558-r2.md",
        "security-review-309.md", "security-review-307.md",
        "slack-post-pr558.md", "slack-post-pr556.md", "slack-post-pr552.md",
        "slack-post.md",
        # FOUND BY SCANNING THE LIVE POOL rather than by reading the convention.
        # An earlier draft of the anchored pattern excluded all three, which would
        # have re-opened the leak this whole change exists to close: a round suffix
        # after a PR number, and a slack-post name whose number carries no `pr`.
        "security-review-pr14-round1.md", "slack-post-546.md", "slack-post-547.md",
    ]:
        assert W._is_debris(fname), f"{fname!r} should be debris"
    # real work: source files, docs, and pr-body.md anywhere but the root
    assert not W._is_debris("app/main.py")
    assert not W._is_debris("docs/pr-body.md")
    assert not W._is_debris("notes.md")
    # the prefix rule must still not over-match a source file that merely starts with
    # the word "coverage" — that IS work.
    assert not W._is_debris("app/coverage_report.py")
    # The pattern is root-only: it applies ONLY via the "/" not in path guard in
    # _is_debris. So a nested docs/explanation.md is NOT debris (it's someone's source
    # doc), while root-level explanation.md IS (a delivered scratch artifact).
    assert not W._is_debris("docs/explanation.md")
    assert not W._is_debris("app/review-comment.md")
    assert not W._is_debris("app/security-review-comment.md")
    # Generic .md files at the root are real work, not debris.
    assert not W._is_debris("plan.md")
    assert not W._is_debris("docs.md")
    # The narrowed pattern intentionally excludes plausible-draft-name collisions:
    # a bare prefix (no compound form) matches nothing, and even review- followed by a
    # non-artifact word like "notes" or "of" is not debris.
    assert not W._is_debris("reviewers-guide.md")
    assert not W._is_debris("review-of-our-hiring-process.md")
    # A PREFIX MAY NOT CARRY ARBITRARY TEXT AFTER IT. Each branch of the pattern
    # runs to `.md$`, so a name that merely STARTS like a generated artifact is
    # real work. Every one of these matched before the anchors went in, and
    # `_is_debris` is the last check before the file is deleted for good.
    assert not W._is_debris("review-1-of-3.md")
    assert not W._is_debris("review-123-draft.md")
    assert not W._is_debris("review-comment-on-the-hiring-process.md")
    assert not W._is_debris("security-review-of-approach.md")
    assert not W._is_debris("slack-post-draft.md")
    assert not W._is_debris("slack-post-announcement.md")
    # THE ACCEPTED RESIDUAL, asserted so it is a decision rather than an oversight.
    # A four-digit run cannot be excluded without dropping real artifacts: PR
    # numbers passed 999 (convivy/cartographer is on #1114), so review-1114.md is a name
    # the platform generates. review-2024.md collides with that shape.
    assert W._is_debris("review-1114.md")
    assert W._is_debris("review-2024.md"), "the residual named in worktrees.py"
    assert not W._is_debris("review-notes.md")
    # What excludes review-proposal.md (and review-prolog, etc.) is the digit requirement:
    # _NUM ends in \d+, and "proposal" has no digits — the optional pr prefix is not the guard.
    assert not W._is_debris("review-proposal.md")
    # review-round3-r2.md is a deliberate non-match: the round\d+ branch already carries
    # the round number in the word, so _ROUND is not appended to it (stacking -r2 would be
    # redundant). Pinned so the asymmetry is a decision, not an oversight.
    assert not W._is_debris("review-round3-r2.md")
    # explanation removed entirely from the pattern — only the exact name is debris.
    assert not W._is_debris("explanation-of-the-architecture.md")
    assert not W._is_debris("explanations.md")
    # _DEBRIS_DIRS (.build, node_modules, …) matches at ANY depth — same as the
    # line-172 `any(p in _DEBRIS_DIRS … for p in parts)`. So a path nested under
    # .build/ IS debris, exactly as frontend/node_modules/ is.
    assert W._is_debris("src/.build/foo.swift")


def _wt(label, *, branch="agent/x", dirty=0, real_dirty=0, ahead=0, locked=False):
    return W.Worktree(
        path=Path(f"/tmp/{label}"), primary=Path("/tmp/repo"), label=label,
        branch=branch, is_primary=False, locked=locked, dirty_files=dirty,
        real_dirty_files=real_dirty, ahead=ahead, behind=0, base_branch="main",
    )


def test_cleanup_candidates_classification(monkeypatch):
    held = _wt("held")
    wts = [
        held,
        _wt("clean"),                                    # at base, no dirt
        _wt("debris-only", dirty=2, real_dirty=0),       # venv/pr-body.md only
        _wt("real-dirty", dirty=3, real_dirty=1),        # has uncommitted work
        _wt("merged-ahead", ahead=2),                    # squash-merged PR
        _wt("live-ahead", ahead=1),                      # unmerged commits
        _wt("detached-ahead", branch=None, ahead=1),     # no branch → no PR check
        _wt("locked-merged", ahead=2, locked=True),      # session worktree — hands off
    ]
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: wts)
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "in_use_map", lambda: {held.path.resolve(): {"run_id": "run-x"}})
    monkeypatch.setattr(W, "pr_merged",
                        lambda wt, gh_env_for: wt.label in {"merged-ahead", "locked-merged"})
    # Round 8: cleanup_candidates now calls unpublished_commits for every candidate
    # it would otherwise call removable, not only an `ahead` one — so "clean" and
    # "debris-only" (never ahead of base) reach this call too, and must read 0 the
    # way a tree with nothing new authored genuinely would.
    monkeypatch.setattr(W, "unpublished_commits",
                        lambda path: 0 if path.name in ("clean", "debris-only") else 1)
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons == {
        "held": "skip:in_use",
        "clean": "removable",
        "debris-only": "removable",
        "real-dirty": "skip:dirty",
        "merged-ahead": "removable:pr-merged",
        "live-ahead": "skip:ahead",
        "detached-ahead": "skip:ahead",
        "locked-merged": "skip:locked",
    }


def test_cleanup_candidates_checks_unpublished_commits_even_when_not_ahead(monkeypatch):
    """Round 8 (reviewer round 7, blocking): `wt.ahead`/`wt.real_dirty_files` came
    from `all_worktrees`'s scan, which ran before this loop could import a dead
    run's leftover private store — so a HEAD that store alone could resolve reads
    as "(0, 0), not ahead" from the SAME git error `_ahead_behind`'s docstring
    documents, not from genuinely having nothing new. A plain, never-ahead
    "removable" classification must still run the fail-closed unpublished_commits
    check rather than trust `wt.ahead` as a reason to skip calling it."""
    called = []
    wt = _wt("plain")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [wt])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "unpublished_commits", lambda path: called.append(path) or 0)
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert called == [wt.path]
    assert reasons["plain"] == "removable"


def test_cleanup_detached_published_is_removable(monkeypatch):
    """A detached-HEAD tree whose commits all exist on a remote is reclaimable.

    The 2026-07-23 fleet had 90 of 274 trees in this state, all stuck at
    skip:ahead because pr_merged structurally cannot handle detached HEAD."""
    wt = _wt("detached-published", branch=None, ahead=1)
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [wt])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["detached-published"] == "removable:published"


def test_cleanup_detached_unpublished_is_skipped(monkeypatch):
    wt = _wt("detached-unpublished", branch=None, ahead=1)
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [wt])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 1)
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["detached-unpublished"] == "skip:ahead"


def test_cleanup_unpublished_commits_error_is_skipped(monkeypatch):
    """A tree git cannot read is never removed — the raises-not-0 contract."""
    import subprocess as _sp
    wt = _wt("unreadable", ahead=1)
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [wt])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "in_use_map", lambda: {})

    def _raises(_path):
        raise _sp.CalledProcessError(128, "git")

    monkeypatch.setattr(W, "unpublished_commits", _raises)
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["unreadable"] == "skip:error"


def test_cleanup_squash_merged_still_reclaimed_via_pr_merged(monkeypatch):
    """A squash-merged branch has locally unpublished commits (the originals were
    squashed into one new commit on the remote). unpublished_commits > 0, so
    the published path can't reclaim it — but pr_merged can."""
    wt = _wt("squash-merged", ahead=2)
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [wt])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 2)
    monkeypatch.setattr(W, "pr_merged", lambda w, gh_env_for: True)
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["squash-merged"] == "removable:pr-merged"


# --- a usage-held run's worktree (issue_01M7QHX87TR617WCKSZMDTEGJ6) ----------
#
# `bin/agentctl`'s `_run_session` allocates the worktree and writes meta.json
# BEFORE a usage hold (`_wait_for_rate_limit_hold`), and that hold runs BEFORE
# `registry.reserve_slot` — deliberately, so a multi-hour hold never holds a
# reservation open past `registry.RESERVATION_TIMEOUT_SECONDS`. For as long as
# a run sleeps in that hold, `registry.list_runs()` has no entry for it at
# all, so `in_use_map`'s registry scan alone cannot see it: on 2026-11-18 the
# daily sweep read two held security-reviewer runs' clean, fully published
# worktrees as `removable:published` and removed them mid-hold. These tests
# exercise the REAL `in_use_map`/`cleanup_candidates` (not monkeypatched),
# with `telemetry.RUNS_ROOT` repointed at the `runs_root` fixture's tmp dir,
# so each is proven against the actual scan.
#
# A held run has no registry entry to corroborate its `dispatcher_pid`
# against either (same reason), so a bare `os.kill(pid, 0)` alone would read
# a RECYCLED pid as this run's live dispatcher forever — the two tests below
# this group's dead-dispatcher case prove that corroboration against
# `dispatcher_pid_started_at` (security review of PR #1244 round 1).


def _now_iso() -> str:
    return _datetime.now(_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# This sandbox denies spawning `ps` outright (`PermissionError` from
# `subprocess.run`), which `usage_window.pid_start_time` reads the same as any
# other unreadable probe — `None`. A default that called the real thing would
# make a held run's start time unreadable here regardless of which pid wrote
# it, and every "still held" test below would read `removable` whether or not
# the fix is correct. This fixed sentinel, paired with `_fake_pid_start_time`,
# stands in for whatever the OS would really report.
_FAKE_DISPATCHER_START_TIME = "synthetic-dispatcher-t0"


def _fake_pid_start_time(monkeypatch, pid: int, value: str | None) -> None:
    """Monkeypatch `usage_window.pid_start_time` so `pid` reads back `value`
    and every other pid reads `None` — the shape a real `ps` probe would
    have, without this sandbox's denial of spawning one."""
    monkeypatch.setattr(W.UW, "pid_start_time",
                        lambda p: value if p == pid else None)


def _write_held_meta(run_dir: Path, *, worktree: Path, hold_checked_at: str,
                     dispatcher_pid: int, held_until: str = "2099-01-01T00:00:00Z",
                     dispatcher_pid_started_at: str | None = _FAKE_DISPATCHER_START_TIME) -> None:
    run_dir.mkdir(parents=True)
    meta = {
        "run_id": run_dir.name, "worktree": str(worktree),
        "held_until": held_until, "hold_checked_at": hold_checked_at,
        "dispatcher_pid": dispatcher_pid,
    }
    if dispatcher_pid_started_at is not None:
        meta["dispatcher_pid_started_at"] = dispatcher_pid_started_at
    (run_dir / "meta.json").write_text(json.dumps(meta))


def test_cleanup_candidates_keeps_a_held_runs_worktree_with_a_live_dispatcher(
        monkeypatch, runs_root):
    """A held run with no registry entry yet, but a recent `hold_checked_at`
    and a live `dispatcher_pid`, keeps its clean, fully published worktree
    out of the removable set. Against the code before this change, `held`
    reads `removable:published` here — the exact bug."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held", ahead=1)
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    _fake_pid_start_time(monkeypatch, _os.getpid(), _FAKE_DISPATCHER_START_TIME)

    _write_held_meta(runs_root / T.today_dir() / "run-heldlive1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid())

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held"] == "skip:in_use"


def test_cleanup_candidates_keeps_a_held_runs_worktree_across_a_three_day_old_bucket(
        monkeypatch, runs_root):
    """A held run whose day-bucket is three days old — the shape run-acb4c128
    actually took (spawned 2026-11-18, held until 2026-11-22T11:00Z, four days
    later) — still keeps its worktree out of the removable set. Against a
    fixed two-day lookback, this run's bucket already fell outside the scan
    and `held` read `removable:published`, the exact bug."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-three-days-old", ahead=1)
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    _fake_pid_start_time(monkeypatch, _os.getpid(), _FAKE_DISPATCHER_START_TIME)

    old_day = (_date.today() - _timedelta(days=3)).isoformat()
    _write_held_meta(runs_root / old_day / "run-heldold001",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid())

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-three-days-old"] == "skip:in_use"


def test_cleanup_candidates_does_not_protect_a_held_run_with_a_dead_dispatcher(
        monkeypatch, runs_root):
    """A held run whose `dispatcher_pid` names no live process does not
    protect its worktree forever — it reads removable as before."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-dead-dispatcher")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-helddead1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=999999)  # guaranteed dead, same convention test_agentctl.py uses

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-dead-dispatcher"] == "removable"


def test_cleanup_candidates_does_not_protect_a_held_run_with_a_recycled_dispatcher_pid(
        monkeypatch, runs_root):
    """A held run's `dispatcher_pid` names a LIVE process (this test process
    itself, guaranteed alive) but its recorded `dispatcher_pid_started_at`
    does not match that pid's current start time — the pid-recycling shape:
    the OS reassigned the recorded number to an unrelated process while this
    run still slept. Must read `removable`, the same as a confirmed-dead
    dispatcher, rather than being protected forever by the bare pid match.

    Against the code before this change (`_dispatcher_pid_alive(pid)` took no
    start time to corroborate against), `held-recycled-pid` reads
    `skip:in_use` here instead."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-recycled-pid")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    # The pid is genuinely alive (it's this test process), and reads back a
    # start time that just doesn't match what meta.json recorded below —
    # the recycling shape, not an unreadable probe.
    _fake_pid_start_time(monkeypatch, _os.getpid(), _FAKE_DISPATCHER_START_TIME)

    _write_held_meta(runs_root / T.today_dir() / "run-heldrecycled1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid(),
                     dispatcher_pid_started_at="Mon Jan  1 00:00:00 2024")

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-recycled-pid"] == "removable"


def test_cleanup_candidates_does_not_protect_a_held_run_with_no_recorded_start_time(
        monkeypatch, runs_root):
    """A held run's `dispatcher_pid` names a live process, but its meta.json
    carries no `dispatcher_pid_started_at` at all to corroborate against —
    an older run, or a hold that never reached the `on_hold` stamp. A bare
    live pid proves nothing on its own, so this reads `removable`, not
    `skip:in_use`.

    Against the code before this change, `held-no-start-time` reads
    `skip:in_use` here instead."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-no-start-time")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-heldnostart1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid(),
                     dispatcher_pid_started_at=None)

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-no-start-time"] == "removable"


def test_in_use_map_does_not_raise_on_an_out_of_range_dispatcher_pid(monkeypatch, runs_root):
    """A held run's `dispatcher_pid` is an out-of-range number (tampered or
    corrupted meta.json, not a shape the dispatcher itself ever writes) —
    `os.kill` raises `OverflowError` for a pid outside the platform's C
    `long` range. `in_use_map()` (reached from `agentctl spawn`'s worktree
    allocation) and `cleanup_candidates()` must not raise, and the held
    worktree must read `removable` rather than being protected by a crash.

    Against the code before this change, `in_use_map()` raises
    `OverflowError` here (security review of PR #1244 round 2)."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-overflow-pid")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-heldoverflow1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=2**64)

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-overflow-pid"] == "removable"


def test_cleanup_candidates_does_not_crash_on_an_out_of_range_dispatcher_pid_as_a_string(
        monkeypatch, runs_root):
    """The same out-of-range pid, but written as a JSON string rather than a
    JSON number — a `dispatcher_pid` read back as `str` still reaches
    `int(pid)` and then `os.kill`, so the `OverflowError` crash is not
    specific to the number having been stored as an int.

    Against the code before this change, `in_use_map()` raises
    `OverflowError` here too."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-overflow-pid-string")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-heldoverflow2",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=str(2**64))

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-overflow-pid-string"] == "removable"


def test_cleanup_candidates_does_not_protect_a_held_run_with_a_negative_dispatcher_pid(
        monkeypatch, runs_root):
    """A held run's `dispatcher_pid` is a negative int — never a shape the
    dispatcher itself writes, but a value `_dispatcher_pid_alive` must still
    read as not held, without raising, rather than being protected forever.

    This assertion already passes against the code before this change
    (`pid <= 0` returns False before `os.kill` is ever called), so it adds
    coverage alongside the string/overflow cases above rather than proving a
    fix on its own."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-negative-pid")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-heldneg1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=-5)

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-negative-pid"] == "removable"


def test_cleanup_candidates_does_not_protect_a_held_run_when_start_time_is_unreadable(
        monkeypatch, runs_root):
    """A held run's `dispatcher_pid` names a live process with a recorded
    `dispatcher_pid_started_at`, but the current start-time probe itself
    fails (`ps` unavailable, or a transient read failure) and returns None.
    A bare live pid proves nothing without a start time to corroborate
    against, so this reads `removable`, the same as the no-recorded-start-
    time case above.

    This assertion already passes against the code before this change (the
    `current is None` branch already returns False), so it adds coverage
    for that existing branch rather than proving a fix."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-unreadable-start-time")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    monkeypatch.setattr(W.UW, "pid_start_time", lambda p: None)

    _write_held_meta(runs_root / T.today_dir() / "run-heldunread1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid())

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-unreadable-start-time"] == "removable"


def test_cleanup_candidates_does_not_protect_a_finished_held_run(monkeypatch, runs_root):
    """A held run that has already finished (`outcome.json` written) does not
    protect its worktree — the run no longer owns it."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-finished")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    run_dir = runs_root / T.today_dir() / "run-heldfinished1"
    _write_held_meta(run_dir, worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid())
    (run_dir / "outcome.json").write_text(json.dumps({"exit_status": "success"}))

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-finished"] == "removable"


def test_cleanup_candidates_still_reads_a_registry_held_worktree_as_skip_in_use(
        monkeypatch, runs_root):
    """A worktree the registry shows in use (an ordinary, non-held live run)
    still reads `skip:in_use`, through the real `in_use_map`/`registry.list_runs`
    path rather than a monkeypatched stand-in — unaffected by the held-run
    overlay added alongside it."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    busy = _wt("registry-held")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [busy])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)

    R.add_run({"run_id": "run-registryheld1", "agent": "coder", "task": "t",
               "started_at": _now_iso(), "repo": "agent-platform",
               "worktree": str(busy.path), "pid": _os.getpid()})

    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["registry-held"] == "skip:in_use"


# Round 3 fixed `os.kill`'s `OverflowError` for an out-of-range `dispatcher_pid`
# but left the per-FIELD shape of the fix: the next malformed field in a held
# run's meta.json still crashes `in_use_map()` (reached from `agentctl
# spawn`'s worktree allocation) and the worktree sweep. These tests exercise
# the per-RECORD fix instead, each proven to raise against the code before
# this change.


def _write_raw_meta(run_dir: Path, content) -> None:
    """Write `content` (any JSON-serializable value, not necessarily a dict)
    as `run_dir`'s meta.json — for the malformed-top-level cases below, where
    `_write_held_meta`'s dict shape doesn't apply."""
    run_dir.mkdir(parents=True)
    (run_dir / "meta.json").write_text(json.dumps(content))


def test_in_use_map_does_not_raise_on_a_dispatcher_pid_of_infinity(monkeypatch, runs_root):
    """A held run's `dispatcher_pid` is the bare JSON literal `Infinity`,
    which `json.loads` accepts by default and reads back as `float('inf')`.
    `int(pid)` then raises `OverflowError` — `_dispatcher_pid_alive`'s own
    `except (TypeError, ValueError)` around that conversion does not catch
    it, since `OverflowError` is neither. `in_use_map()` (reached from
    `agentctl spawn`'s worktree allocation) and `cleanup_candidates()` must
    not raise, and the held worktree must read `removable` rather than being
    protected by a crash.

    Against the code before this change, `in_use_map()` raises
    `OverflowError` here (security review of PR #1244 round 3)."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-infinity-pid")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-heldinf1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=float("inf"))

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-infinity-pid"] == "removable"


def test_in_use_map_does_not_raise_on_a_dispatcher_pid_of_negative_infinity(
        monkeypatch, runs_root):
    """Same as above for `-Infinity` — `int(float('-inf'))` also raises
    `OverflowError`, not just the positive case."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-negative-infinity-pid")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-heldninf1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=float("-inf"))

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-negative-infinity-pid"] == "removable"


@pytest.mark.parametrize("bad_worktree,tag", [
    (404, "int"),
    (True, "bool"),
    ([1, 2], "list"),
    ({"a": 1}, "dict"),
])
def test_in_use_map_skips_a_held_run_whose_worktree_field_is_not_a_string(
        monkeypatch, runs_root, bad_worktree, tag):
    """A held run's `worktree` field is not a string — an int, a bool, a
    list, or a dict, none of them a shape the dispatcher itself ever writes,
    but any of them readable from a tampered or corrupted meta.json. `Path(wt)`
    raises `TypeError` for all four. `in_use_map()` must not raise on the bad
    record, and every OTHER valid held run in the same scan must still be
    protected — the per-record fix must not let one bad record take the
    whole scan down with it.

    Against the code before this change, `in_use_map()` raises `TypeError`
    here for each of the four parametrized values."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    good = _wt(f"held-good-beside-{tag}-worktree")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [good])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    _fake_pid_start_time(monkeypatch, _os.getpid(), _FAKE_DISPATCHER_START_TIME)

    _write_held_meta(runs_root / T.today_dir() / f"run-heldgood{tag}1",
                     worktree=good.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid())
    _write_raw_meta(runs_root / T.today_dir() / f"run-heldbad{tag}1", {
        "run_id": f"run-heldbad{tag}1", "worktree": bad_worktree,
        "held_until": "2099-01-01T00:00:00Z", "hold_checked_at": _now_iso(),
        "dispatcher_pid": _os.getpid(),
        "dispatcher_pid_started_at": _FAKE_DISPATCHER_START_TIME,
    })

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons[f"held-good-beside-{tag}-worktree"] == "skip:in_use"


@pytest.mark.parametrize("top_level,tag", [
    ([1, 2, 3], "list"),
    (None, "null"),
    ("not-an-object", "string"),
    (7, "number"),
])
def test_in_use_map_does_not_raise_when_a_meta_json_top_level_is_not_a_dict(
        monkeypatch, runs_root, top_level, tag):
    """A run's meta.json parses to valid JSON, but its top level is not an
    object — a list, `null`, a string, or a number. `meta.get("worktree")`
    then raises `AttributeError`, since none of those four types has a
    `.get` method. `in_use_map()` must not raise.

    Against the code before this change, `in_use_map()` raises
    `AttributeError` here for each of the four parametrized values."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    _write_raw_meta(runs_root / T.today_dir() / f"run-heldnotdict{tag}1", top_level)

    W.in_use_map()  # must not raise


def test_in_use_map_skips_a_held_run_whose_worktree_path_has_a_symlink_loop(
        monkeypatch, runs_root, tmp_path):
    """A held run's `worktree` field names a path that is itself a symlink
    loop — two symlinks each pointing at the other — which makes
    `Path.resolve()` raise `RuntimeError` on the Python 3.11 CI pins
    (security review of PR #1244 round 3). `in_use_map()` must not raise,
    and the run must read as not held rather than protected by a crash.

    Against the code before this change, `in_use_map()` raises `RuntimeError`
    here."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-symlink-loop")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    _fake_pid_start_time(monkeypatch, _os.getpid(), _FAKE_DISPATCHER_START_TIME)

    loop_a = tmp_path / "synthetic-loop-a"
    loop_b = tmp_path / "synthetic-loop-b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    _write_held_meta(runs_root / T.today_dir() / "run-heldsymloop1",
                     worktree=loop_a, hold_checked_at=_now_iso(),
                     dispatcher_pid=_os.getpid())

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-symlink-loop"] == "removable"


def test_in_use_map_skips_a_held_run_whose_worktree_string_has_an_embedded_nul(
        monkeypatch, runs_root):
    """A held run's `worktree` field is a string holding an embedded NUL
    byte, which makes `Path.resolve()` raise `ValueError` (`embedded null
    byte`) — found by the security review of PR #1244 round 3. `in_use_map()`
    must not raise, and the run must read as not held rather than protected
    by a crash.

    Against the code before this change, `in_use_map()` raises `ValueError`
    here."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-nul-worktree")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    _fake_pid_start_time(monkeypatch, _os.getpid(), _FAKE_DISPATCHER_START_TIME)

    _write_held_meta(runs_root / T.today_dir() / "run-heldnul1",
                     worktree=Path("synthetic-nul-\x00-worktree"),
                     hold_checked_at=_now_iso(), dispatcher_pid=_os.getpid())

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-nul-worktree"] == "removable"


def test_cleanup_candidates_does_not_protect_a_held_run_with_a_true_dispatcher_pid(
        monkeypatch, runs_root):
    """A held run's `dispatcher_pid` is the bool `True` — the
    `isinstance(pid, bool)` guard `_dispatcher_pid_alive` already has reads
    it as not held without reaching `int(pid)` or `os.kill` at all. This
    assertion already passes against the code before this change (the guard
    was added in round 3), so it adds coverage for that branch rather than
    proving a fix."""
    monkeypatch.setattr(T, "RUNS_ROOT", runs_root)
    held = _wt("held-true-pid")
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: [held])
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)

    _write_held_meta(runs_root / T.today_dir() / "run-heldtrue1",
                     worktree=held.path, hold_checked_at=_now_iso(),
                     dispatcher_pid=True)

    W.in_use_map()  # must not raise
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["held-true-pid"] == "removable"


# --- venv symlink -----------------------------------------------------------


def test_link_primary_venv_creates_symlink(fake_convivy):
    """_link_primary_venv symlinks a primary .venv into the worktree."""
    primary = fake_convivy / "cartographer"
    (primary / ".venv" / "bin").mkdir(parents=True)
    target = fake_convivy / "worktrees" / "cartographer.test"
    target.mkdir(parents=True)

    W._link_primary_venv(primary, target)

    symlink = target / ".venv"
    assert symlink.is_symlink()
    assert symlink.resolve() == (primary / ".venv").resolve()


def test_link_primary_venv_skips_when_primary_lacks_venv(fake_convivy):
    """No symlink when the primary has no .venv (e.g. repos without a venv)."""
    primary = fake_convivy / "cartographer"
    target = fake_convivy / "worktrees" / "cartographer.test"
    target.mkdir(parents=True)

    W._link_primary_venv(primary, target)

    assert not (target / ".venv").exists()


def test_link_primary_venv_replaces_stale_symlink(fake_convivy):
    """A stale/broken symlink is replaced with a fresh one."""
    primary = fake_convivy / "cartographer"
    (primary / ".venv" / "bin").mkdir(parents=True)
    stale_target = fake_convivy / "nonexistent" / ".venv"
    stale_target.parent.mkdir(parents=True)
    target = fake_convivy / "worktrees" / "cartographer.test"
    target.mkdir(parents=True)
    (target / ".venv").symlink_to(str(stale_target), target_is_directory=True)
    assert not (target / ".venv").resolve().exists()  # broken

    W._link_primary_venv(primary, target)

    symlink = target / ".venv"
    assert symlink.is_symlink()
    assert symlink.resolve() == (primary / ".venv").resolve()


def test_link_primary_venv_skips_on_correct_symlink(fake_convivy):
    """Already-correct symlink is a no-op (no unnecessary unlink/re-link)."""
    primary = fake_convivy / "cartographer"
    (primary / ".venv" / "bin").mkdir(parents=True)
    target = fake_convivy / "worktrees" / "cartographer.test"
    target.mkdir(parents=True)
    (target / ".venv").symlink_to(str(primary / ".venv"), target_is_directory=True)

    W._link_primary_venv(primary, target)

    symlink = target / ".venv"
    assert symlink.is_symlink()
    assert symlink.resolve() == (primary / ".venv").resolve()


def test_link_primary_venv_refuses_a_real_directory(fake_convivy):
    """A worktree whose `.venv` is a real directory (e.g. checked out from a
    branch that committed its own) is refused rather than left in place or
    replaced — the worktree's `.venv` must always be the symlink this
    function creates."""
    primary = fake_convivy / "cartographer"
    (primary / ".venv" / "bin").mkdir(parents=True)
    target = fake_convivy / "worktrees" / "cartographer.test"
    target.mkdir(parents=True)
    (target / ".venv").mkdir()  # real directory, not a symlink
    marker = target / ".venv" / "IM_A_REAL_DIR"
    marker.write_text("")

    with pytest.raises(W.WorktreeVenvConflict):
        W._link_primary_venv(primary, target)

    # Real directory left exactly as found, not replaced by a symlink.
    assert not (target / ".venv").is_symlink()
    assert marker.exists()


def test_link_primary_venv_refuses_a_committed_venv_without_running_it(fake_convivy):
    """A worktree whose `.venv/bin/python` is a committed script (the shape a
    branch that committed its own `.venv` would take) is refused before that
    script ever runs — the refusal happens in the symlink step itself, never
    by executing whatever the worktree's own `.venv` holds."""
    primary = fake_convivy / "sample"
    (primary / ".venv" / "bin").mkdir(parents=True)
    target = fake_convivy / "worktrees" / "sample.test"
    (target / ".venv" / "bin").mkdir(parents=True)
    marker = fake_convivy / "ran-the-worktrees-own-python"
    fake_python = target / ".venv" / "bin" / "python"
    fake_python.write_text(f"#!/bin/sh\ntouch {marker}\n")
    fake_python.chmod(0o755)

    with pytest.raises(W.WorktreeVenvConflict):
        W._link_primary_venv(primary, target)

    assert not marker.exists()


def test_link_primary_venv_refuses_a_real_file(fake_convivy):
    """`.venv` as a plain file (not a directory) is refused the same way."""
    primary = fake_convivy / "sample"
    (primary / ".venv" / "bin").mkdir(parents=True)
    target = fake_convivy / "worktrees" / "sample.test"
    target.mkdir(parents=True)
    (target / ".venv").write_text("not a directory")

    with pytest.raises(W.WorktreeVenvConflict):
        W._link_primary_venv(primary, target)

    assert (target / ".venv").is_file()


def test_link_primary_venv_noop_when_target_is_primary(fake_convivy):
    """A `purpose=None` call (`allocate_worktree`'s reuse branch for a
    private crew's home or any `keeps_primary` dispatch) passes the primary
    as both arguments. The primary's own `.venv`, real directory included,
    IS the venv already in place there, so this must return without raising
    WorktreeVenvConflict and must leave it exactly as found — never
    unlinked, never replaced."""
    primary = fake_convivy / "cartographer"
    (primary / ".venv" / "bin").mkdir(parents=True)
    marker = primary / ".venv" / "IM_THE_REAL_VENV"
    marker.write_text("")

    W._link_primary_venv(primary, primary)

    assert (primary / ".venv").is_dir()
    assert not (primary / ".venv").is_symlink()
    assert marker.exists()


def test_cleanup_skip_precedence_unchanged(monkeypatch):
    """Skip checks fire in order: in_use > locked > dirty > ahead."""
    locked_ahead = _wt("locked-ahead", ahead=2, locked=True)
    held_dirty = _wt("held-dirty", real_dirty=1)
    wts = [locked_ahead, held_dirty]
    monkeypatch.setattr(W, "all_worktrees", lambda *, base_branch, **_kw: wts)
    monkeypatch.setattr(W, "is_dispatched", lambda p: True)
    monkeypatch.setattr(W, "in_use_map",
                        lambda: {held_dirty.path.resolve(): {"run_id": "x"}})
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    monkeypatch.setattr(W, "pr_merged", lambda w, gh_env_for: True)
    reasons = {c.worktree.label: c.reason for c in W.cleanup_candidates()}
    assert reasons["locked-ahead"] == "skip:locked"
    assert reasons["held-dirty"] == "skip:in_use"


def test_recheck_candidate_catches_hold(monkeypatch):
    wt = _wt("will-be-held")
    c = W.CleanupCandidate(wt, "removable")
    monkeypatch.setattr(W, "in_use_map",
                        lambda: {wt.path.resolve(): {"run_id": "new-run"}})
    assert W.recheck_candidate(c) == ("skip:in_use", 0)


def test_recheck_candidate_catches_lock(monkeypatch):
    wt = _wt("will-be-locked")
    c = W.CleanupCandidate(wt, "removable")
    locked_wt = _wt("will-be-locked", locked=True)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [locked_wt])
    assert W.recheck_candidate(c) == ("skip:locked", 0)


def test_recheck_candidate_vanished_is_skipped(monkeypatch):
    wt = _wt("vanished")
    c = W.CleanupCandidate(wt, "removable")
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [])
    assert W.recheck_candidate(c) == ("skip:vanished", 0)


def test_recheck_candidate_safe_returns_none_and_fresh_dirty(monkeypatch):
    """(None, fresh_dirty_files) is the safe-to-remove contract; caller uses fresh_dirty for --force."""
    wt = _wt("safe", dirty=3, real_dirty=0)  # stale snapshot: 3 debris files
    c = W.CleanupCandidate(wt, "removable")
    fresh_wt = _wt("safe", dirty=5, real_dirty=0)  # fresh: debris grew since classification
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [fresh_wt])
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    skip_reason, fresh_dirty = W.recheck_candidate(c)
    assert skip_reason is None
    assert fresh_dirty == 5  # fresh count, not the stale snapshot (3)


def test_recheck_candidate_catches_real_dirty(monkeypatch):
    """A real tracked-file modification appearing after classification is caught."""
    wt = _wt("will-get-dirty")
    c = W.CleanupCandidate(wt, "removable")
    fresh_wt = _wt("will-get-dirty", dirty=1, real_dirty=1)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [fresh_wt])
    assert W.recheck_candidate(c) == ("skip:dirty", 0)


def test_recheck_candidate_catches_new_commits_on_published(monkeypatch):
    """A removable:published tree that gains local commits before removal is caught."""
    wt = _wt("published", ahead=1)
    c = W.CleanupCandidate(wt, "removable:published")
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [wt])
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 1)
    assert W.recheck_candidate(c) == ("skip:ahead", 0)


def test_recheck_candidate_published_commits_error_is_skipped(monkeypatch):
    """The raises-not-0 contract on unpublished_commits is preserved in recheck."""
    import subprocess as _sp
    wt = _wt("published-unreadable", ahead=1)
    c = W.CleanupCandidate(wt, "removable:published")
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [wt])

    def _raises(_path):
        raise _sp.CalledProcessError(128, "git")

    monkeypatch.setattr(W, "unpublished_commits", _raises)
    assert W.recheck_candidate(c) == ("skip:error", 0)


def test_recheck_candidate_published_still_zero_is_safe(monkeypatch):
    """A removable:published tree whose unpublished count is still 0 remains removable."""
    wt = _wt("still-published", ahead=1)
    c = W.CleanupCandidate(wt, "removable:published")
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [wt])
    monkeypatch.setattr(W, "unpublished_commits", lambda path: 0)
    skip_reason, fresh_dirty = W.recheck_candidate(c)
    assert skip_reason is None


def test_recheck_candidate_checks_unpublished_commits_for_plain_removable_too(monkeypatch):
    """Round 8: unpublished_commits is now re-run for EVERY reason, not only
    removable:published — the same widening cleanup_candidates makes, and for the
    same reason: a plain "removable" classification may have been reached because
    `wt.ahead` read a git error as "not ahead" rather than a genuine zero."""
    called = []
    wt = _wt("plain-removable")
    c = W.CleanupCandidate(wt, "removable")
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [wt])
    monkeypatch.setattr(W, "unpublished_commits", lambda path: called.append(path) or 999)
    skip_reason, _ = W.recheck_candidate(c)
    assert called == [wt.path.resolve()]
    assert skip_reason == "skip:ahead"


def test_recheck_candidate_ignores_unpublished_commits_for_pr_merged(monkeypatch):
    """A removable:pr-merged tree is EXPECTED to have unpublished commits — a squash
    rewrites them away on the remote — so a positive count there is not a state
    change, unlike every other reason. unpublished_commits is still called (the
    fail-closed check runs either way), just not acted on the same way."""
    called = []
    wt = _wt("squash-merged", ahead=2)
    c = W.CleanupCandidate(wt, "removable:pr-merged")
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "list_worktrees", lambda primary, **kw: [wt])
    monkeypatch.setattr(W, "unpublished_commits", lambda path: called.append(path) or 2)
    skip_reason, _ = W.recheck_candidate(c)
    assert called == [wt.path.resolve()]
    assert skip_reason is None


def test_pr_merged_no_gh_or_branch(monkeypatch):
    # no branch → never merged; no gh on the machine → fail safe (don't reap)
    assert W.pr_merged(_wt("detached", branch=None), None) is False
    monkeypatch.setattr(W, "_gh_path", lambda: None)
    assert W.pr_merged(_wt("x", ahead=1), None) is False


# --- _origin_github_slug: the slug pr_merged mints a token for comes from the
# worktree's own `origin` remote, not from a registry lookup -----------------

def test_origin_github_slug_parses_the_https_form(tmp_path, monkeypatch):
    monkeypatch.setattr(
        W.subprocess, "run",
        lambda *a, **k: type("P", (), {"returncode": 0,
                                       "stdout": "https://github.com/convivy/widget.git\n"})())
    assert W._origin_github_slug(tmp_path) == "convivy/widget"


def test_origin_github_slug_is_none_without_a_github_remote(tmp_path, monkeypatch):
    monkeypatch.setattr(
        W.subprocess, "run",
        lambda *a, **k: type("P", (), {"returncode": 1, "stdout": ""})())
    assert W._origin_github_slug(tmp_path) is None


# --- the GitHub credential seam (company/decisions/0027): every `gh` call
# runs on a token minted from the install's own GitHub App, never the
# operator's `gh` login ------------------------------------------------------

def test_pr_merged_threads_the_minted_tokens_env_into_the_gh_call(monkeypatch):
    """Drives the real `GA.read_token_env` (only `GA.installed_app` and
    `GA.mint_token` are stubbed — `GA.gh_env` runs for real, and `git remote
    get-url` is stubbed so the test needs no real checkout): the minted
    token lands in `GH_TOKEN`, and `GH_CONFIG_DIR` is an empty, throwaway
    directory, on the `gh pr list` call.

    The stubbed `mint_token` revokes its token the instant the `with` block
    that yielded it exits; `fake_run` asserts the token it was handed is
    still live, so a `gh` call running after that block had already closed
    (PR #1254's `publish_scan` shape) would fail here too."""
    wt = _wt("squash-merged", ahead=2)
    monkeypatch.setattr(W, "_gh_path", lambda: "/opt/homebrew/bin/gh")
    monkeypatch.setattr(W, "_origin_github_slug", lambda path: "convivy/widget")
    monkeypatch.setattr(
        W.GA, "installed_app",
        lambda: W.GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))

    ledger = RevocationLedger()

    def _check(repo_slug, verb):
        assert repo_slug == "convivy/widget"
        assert verb == "read"

    monkeypatch.setattr(W.GA, "mint_token",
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

    monkeypatch.setattr(W.subprocess, "run", fake_run)
    with W.GA.read_token_pool() as gh_env_for:
        assert W.pr_merged(wt, gh_env_for) is False
    assert captured, "gh must have been called with the minted token's environment"


def test_pr_merged_a_mint_failure_runs_no_gh_process(monkeypatch):
    """A repo whose token cannot be minted never runs `gh pr list` — the same
    fail-safe shape as no gh binary or no branch, never a reason to reap."""
    wt = _wt("squash-merged", ahead=2)
    monkeypatch.setattr(W, "_gh_path", lambda: "/opt/homebrew/bin/gh")
    monkeypatch.setattr(W, "_origin_github_slug", lambda path: "convivy/widget")

    def failing_env_for(repo_slug):
        raise W.GA.Unreadable("no App key configured at .../app.pem")

    calls = []
    monkeypatch.setattr(W.subprocess, "run", lambda *a, **k: calls.append((a, k)))

    assert W.pr_merged(wt, failing_env_for) is False
    assert calls == [], "a mint failure must never fall back to running gh"


def test_dirty_counts_in_real_repo(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "tracked.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-qm", "init"], check=True)
    (tmp_path / "pr-body.md").write_text("body\n")            # debris
    (tmp_path / ".venv").mkdir()                              # debris
    (tmp_path / ".venv" / "cfg").write_text("")
    (tmp_path / "tracked.py").write_text("x = 2\n")           # real modification
    total, real = W._dirty_counts(tmp_path)
    assert total == 3
    assert real == 1


def test_new_debris_entries_in_real_repo(tmp_path):
    """Pin each new debris name: .build dirs, root scratch artifacts.

    A tree held only by .build or root scratch files is removable (real_dirty=0).
    A tree with a MODIFIED TRACKED file + these debris files is preserved.
    A nested file of a debris name does NOT make a tree removable."""
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "tracked.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-qm", "init"], check=True)

    # .build dir alone → removable (real_dirty=0)
    (tmp_path / ".build").mkdir()
    (tmp_path / ".build" / "foo.o").write_text("obj\n")
    total, real = W._dirty_counts(tmp_path)
    # `git status --porcelain` collapses an entirely-untracked directory to a single
    # entry (?? .build/), so 1 file inside → total == 1, not 2.
    assert total == 1, f"expected 1 (collapsed dir entry), got {total}"
    assert real == 0, f".build alone should be debris, got real_dirty={real}"

    # .build + root scratch files alone → removable
    (tmp_path / "explanation.md").write_text("explainer output\n")
    (tmp_path / "review-comment.md").write_text("review\n")
    total, real = W._dirty_counts(tmp_path)
    assert total == 3
    assert real == 0, f"all debris (new root files + .build), got real_dirty={real}"

    # Same debris + a MODIFIED TRACKED file → preserved (real_dirty > 0)
    (tmp_path / "tracked.py").write_text("x = 2\n")
    total, real = W._dirty_counts(tmp_path)
    assert total == 4, f"expected 4 (3 untracked + 1 modified tracked), got {total}"
    assert real == 1, f"modified tracked file must preserve tree, got real_dirty={real}"

    # Replace tracked.py and add nested debris-name files → preserved
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-qam", "restore"], check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "explanation.md").write_text("source doc, not debris\n")
    total, real = W._dirty_counts(tmp_path)
    assert total == 4  # 3 old untracked (.build/, explanation.md, review-comment.md) + 1 nested
    assert real == 1, "nested explanation.md is NOT root-level — must count as real"

    # unlanded_entries must agree with _dirty_counts on the same tree
    entries = W.unlanded_entries(tmp_path)
    assert len(entries) == 1, (
        f"only the nested explanation.md should appear in unlanded_entries, "
        f"got {len(entries)}: {entries}")


# --- commit-pinned worktrees (ARCH-184, review integrity) -------------------

def _real_repo_with_two_commits(tmp_path, monkeypatch):
    """A real git primary at <root>/cartographer with two commits; returns (c1, c2)."""
    import subprocess
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    primary = tmp_path / "cartographer"
    primary.mkdir()

    def git(*a):
        return subprocess.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    git("init", "-q", "-b", "main")
    (primary / "f.py").write_text("v = 1\n")
    git("add", ".")
    git("commit", "-qm", "c1")
    c1 = git("rev-parse", "HEAD").stdout.strip()
    (primary / "f.py").write_text("v = 2\n")
    git("commit", "-qam", "c2")
    c2 = git("rev-parse", "HEAD").stdout.strip()
    return c1, c2


def _head_of(path):
    import subprocess
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


def test_allocate_pins_new_worktree_to_commit(tmp_path, monkeypatch):
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)
    wt = W.allocate_worktree("cartographer", "reviewer-x", commit=c1)
    assert _head_of(wt) == c1  # detached at the pinned (older) commit, not main's tip


def test_allocate_reuse_force_resets_to_commit(tmp_path, monkeypatch):
    # The stale-review fix: a reused review worktree must be forced to the new
    # head, not returned as-is at its round-1 HEAD.
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)
    wt1 = W.allocate_worktree("cartographer", "reviewer-x", commit=c1)
    assert _head_of(wt1) == c1
    wt2 = W.allocate_worktree("cartographer", "reviewer-x", commit=c2)  # same purpose → reuse
    assert wt2 == wt1 and _head_of(wt2) == c2  # force-reset to the new head


def test_allocate_reuse_pin_discards_local_dirt(tmp_path, monkeypatch):
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)
    wt = W.allocate_worktree("cartographer", "reviewer-x", commit=c1)
    (wt / "f.py").write_text("tampered\n")        # a stray edit in the review tree
    (wt / "junk.txt").write_text("debris\n")
    W.allocate_worktree("cartographer", "reviewer-x", commit=c2)  # re-pin
    assert _head_of(wt) == c2
    assert (wt / "f.py").read_text() == "v = 2\n"  # reset --hard restored tracked
    assert not (wt / "junk.txt").exists()          # clean -fdx removed untracked


def test_pin_refused_on_primary(tmp_path, monkeypatch):
    c1, _ = _real_repo_with_two_commits(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="primary"):
        W.allocate_worktree("cartographer", None, commit=c1)  # never hard-reset the human's tree


def test_pin_bogus_commit_raises(tmp_path, monkeypatch):
    _real_repo_with_two_commits(tmp_path, monkeypatch)
    with pytest.raises(W.WorktreePinError):
        W.allocate_worktree("cartographer", "reviewer-y", commit="deadbeef" * 5)


# --- report_created (round-3 security review, issue_01M5CSFQ6XGEB7JVA0ATF3EN32) ---
#
# `bin/agentctl`'s swift-resolve gate must know, from `allocate_worktree`
# itself, whether THIS call actually created the worktree — a reused
# `commit=None` target is handed back completely unreset, so nothing about
# its content proves what a prior dispatch left there.


def test_report_created_true_for_a_brand_new_worktree(tmp_path, monkeypatch):
    _real_repo_with_two_commits(tmp_path, monkeypatch)
    path, created = W.allocate_worktree("cartographer", "coder-x", report_created=True)
    assert created is True
    assert path == W.desired_path("cartographer", "coder-x")


def test_report_created_false_for_a_reused_unpinned_worktree(tmp_path, monkeypatch):
    _real_repo_with_two_commits(tmp_path, monkeypatch)
    path1, created1 = W.allocate_worktree("cartographer", "coder-x", report_created=True)
    assert created1 is True
    path2, created2 = W.allocate_worktree("cartographer", "coder-x", report_created=True)
    assert (path2, created2) == (path1, False)


def test_report_created_false_for_a_reused_pinned_worktree(tmp_path, monkeypatch):
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)
    path1, created1 = W.allocate_worktree("cartographer", "reviewer-x", commit=c1, report_created=True)
    assert created1 is True
    path2, created2 = W.allocate_worktree("cartographer", "reviewer-x", commit=c2, report_created=True)
    assert (path2, created2) == (path1, False)


def test_report_created_defaults_to_the_plain_path_when_omitted(tmp_path, monkeypatch):
    """Every caller that doesn't ask for `report_created` keeps getting a bare
    `Path` back — this kwarg must not change the default return shape."""
    _real_repo_with_two_commits(tmp_path, monkeypatch)
    path = W.allocate_worktree("cartographer", "coder-x")
    assert path == W.desired_path("cartographer", "coder-x")


# --- fetch_origin_first (platform/specs/reviewers-run-under-their-allow-list) ---


def _add_fake_origin(primary, tmp_path, monkeypatch):
    """A bare `origin` remote for `primary`, with one `fetch` call instrumented —
    returns a path whose mtime changes on every fetch, so a test can show whether
    this call actually ran a fetch at all, not merely that it skipped the
    not-present-locally branch (which would also leave the commit present)."""
    import subprocess

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "-C", str(primary), "remote", "add", "origin", str(origin)],
                   check=True, capture_output=True)
    calls = tmp_path / "fetch-calls.txt"
    calls.write_text("")
    real_git = W._git

    def spy(repo, *args, **kwargs):
        if args[:2] == ("fetch", "origin"):
            with calls.open("a") as f:
                f.write("fetch\n")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(W, "_git", spy)
    return calls


def test_fetch_origin_first_fetches_even_when_the_commit_is_already_present(
        tmp_path, monkeypatch):
    """The fix itself: a review-class dispatch's allow-list grants no `git fetch`
    at all, so this pin is its only chance to see a fresh `origin/main` — even on
    a re-dispatch onto a worktree that already has the pinned commit, where the
    OLD (every other caller's) behavior skips the fetch entirely."""
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)
    calls = _add_fake_origin(tmp_path / "cartographer", tmp_path, monkeypatch)
    wt = W.allocate_worktree("cartographer", "reviewer-x", commit=c1)
    assert _head_of(wt) == c1
    calls.write_text("")  # only count the SECOND call below

    W.allocate_worktree("cartographer", "reviewer-x", commit=c1, fetch_origin_first=True)
    assert calls.read_text().strip() == "fetch", \
        "fetch_origin_first=True must fetch even though the commit was already present"


def test_without_fetch_origin_first_a_present_commit_skips_the_fetch(tmp_path, monkeypatch):
    """The unchanged default: every caller before this parameter existed, and
    every non-review caller today, never pays for a fetch it does not need."""
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)
    calls = _add_fake_origin(tmp_path / "cartographer", tmp_path, monkeypatch)
    W.allocate_worktree("cartographer", "reviewer-x", commit=c1)
    calls.write_text("")

    W.allocate_worktree("cartographer", "reviewer-x", commit=c1)  # fetch_origin_first defaults False
    assert calls.read_text() == "", \
        "the commit was already present locally; this must not have fetched at all"


def test_fetch_origin_first_on_a_brand_new_worktree_still_fetches_once(tmp_path, monkeypatch):
    """`_git_worktree_add`'s own branch (no existing target) must thread the same
    parameter — not only the reuse/re-pin path `_pin_existing_to_commit` covers."""
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)
    calls = _add_fake_origin(tmp_path / "cartographer", tmp_path, monkeypatch)
    wt = W.allocate_worktree("cartographer", "reviewer-x", commit=c1, fetch_origin_first=True)
    assert _head_of(wt) == c1
    assert calls.read_text().strip() == "fetch"


# --- a new branch is cut from a FRESH origin/main, not a stale local main (CQ-245) ---


def _repo_with_origin_ahead_of_local_main(tmp_path, monkeypatch):
    """A real `cartographer` primary cloned from an `origin` remote, where `origin/main` has
    since moved ahead of the primary's own local `main` — e.g. something else pushed
    to the shared remote while this checkout never pulled. Returns
    (primary, local_main_sha, origin_main_sha), the two deliberately different so a
    test can tell which one a new branch was actually cut from."""
    import subprocess
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    primary = tmp_path / "cartographer"
    subprocess.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return subprocess.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    local_main = g("rev-parse", "HEAD").stdout.strip()

    # Advance origin's main from a second clone, so the primary's own local main
    # does not move with it — the drift that produced CQ-245.
    other_clone = tmp_path / "other-clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(other_clone)], check=True)

    def g2(*a):
        return subprocess.run(
            ["git", "-C", str(other_clone), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (other_clone / "f.py").write_text("v = 2\n")
    g2("commit", "-qam", "c2")
    g2("push", "-q", "origin", "main")
    origin_main = g2("rev-parse", "HEAD").stdout.strip()

    return primary, local_main, origin_main


def test_new_branch_starts_at_origin_main_not_a_stale_local_main(tmp_path, monkeypatch):
    primary, local_main, origin_main = _repo_with_origin_ahead_of_local_main(tmp_path, monkeypatch)
    assert local_main != origin_main, "the fixture must leave the two refs apart"
    wt = W.allocate_worktree("cartographer", "coder-x")
    assert _head_of(wt) == origin_main, \
        "a new coder branch must be cut from origin/main, not the primary's own stale main"


def test_new_branch_with_no_origin_remote_cuts_from_local_main(tmp_path, monkeypatch):
    c1, c2 = _real_repo_with_two_commits(tmp_path, monkeypatch)  # no origin remote at all
    wt = W.allocate_worktree("cartographer", "coder-x")
    assert _head_of(wt) == c2, "with no origin remote, local main's own tip is the only base"


def test_new_branch_refuses_when_origin_has_no_main_ref(tmp_path, monkeypatch):
    """`origin` exists but was never pushed a `main` (e.g. a default-branch rename) —
    refusing beats silently falling back to local main (ARCH-184's reasoning, applied
    to a fresh-branch base rather than a pinned commit)."""
    import subprocess
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "trunk", str(origin)], check=True)
    primary = tmp_path / "cartographer"
    subprocess.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return subprocess.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "trunk")

    with pytest.raises(ValueError, match="refs/remotes/origin/main"):
        W.allocate_worktree("cartographer", "coder-x")
    assert not W.desired_path("cartographer", "coder-x").exists(), \
        "a refused allocation must not leave a worktree behind"


def test_new_branch_refuses_when_origin_fetch_fails(tmp_path, monkeypatch):
    """A fetch that fails outright (network down, credential refused, a GitHub
    outage) must refuse the dispatch, not fall through to whatever
    `origin/main` was cached from the primary's last successful fetch — the
    same CQ-245 defect, with `fetch` itself failing rather than merely never
    having been run."""
    import subprocess
    primary, local_main, origin_main = _repo_with_origin_ahead_of_local_main(tmp_path, monkeypatch)
    assert local_main != origin_main, "the fixture must leave the two refs apart"
    cached = subprocess.run(
        ["git", "-C", str(primary), "rev-parse", "refs/remotes/origin/main"],
        check=True, capture_output=True, text=True).stdout.strip()
    assert cached == local_main, \
        "the stale ref must already be cached before the remote is broken"

    subprocess.run(
        ["git", "-C", str(primary), "remote", "set-url", "origin",
         str(tmp_path / "does-not-exist.git")],
        check=True)

    with pytest.raises(ValueError, match="git fetch origin failed"):
        W.allocate_worktree("cartographer", "coder-x")
    assert not W.desired_path("cartographer", "coder-x").exists(), \
        "a refused allocation must not leave a worktree behind"
    branch_check = subprocess.run(
        ["git", "-C", str(primary), "rev-parse", "--verify",
         "refs/heads/agent/coder-x"],
        capture_output=True, text=True)
    assert branch_check.returncode != 0, \
        "a refused allocation must not leave a branch behind either"


def test_new_branch_ignores_a_tag_shadowing_origin_main(tmp_path, monkeypatch):
    """A tag literally named `origin/main` resolves ahead of the remote-tracking
    branch under a bare `git rev-parse origin/main` (agent-platform#681, #682) —
    `_fresh_base_sha` must resolve the qualified `refs/remotes/origin/main`, not
    fall into that shadow."""
    import subprocess
    primary, local_main, origin_main = _repo_with_origin_ahead_of_local_main(tmp_path, monkeypatch)
    assert local_main != origin_main, "the fixture must leave the two refs apart"
    subprocess.run(["git", "-C", str(primary), "tag", "origin/main", local_main],
                   check=True)

    wt = W.allocate_worktree("cartographer", "coder-x")
    assert _head_of(wt) == origin_main, \
        "a tag named origin/main must not shadow the remote-tracking branch"


# --- PR-branch reuse (ARCH-347, the round-fix divergence fix) ----------------

def _repo_with_origin_and_pr_branch(tmp_path, monkeypatch, branch="agent/coder-fix-x"):
    """A real `cartographer` primary with an `origin` remote and an existing PR branch pushed to
    it — the shape allocate_on_branch operates on. Returns (primary, branch, pr_tip).

    The local branch ref is deleted after push so the branch lives ONLY on origin, which
    is the reaped-between-rounds case that made "just reuse the original tree" insufficient
    (verified live: some open PRs keep their tree, some don't)."""
    import subprocess
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    primary = tmp_path / "cartographer"
    subprocess.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return subprocess.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    g("checkout", "-q", "-b", branch)
    (primary / "f.py").write_text("v = 2\n")
    g("commit", "-qam", "pr head")
    g("push", "-q", "origin", branch)
    pr_tip = g("rev-parse", "HEAD").stdout.strip()
    g("checkout", "-q", "main")
    g("branch", "-qD", branch)            # branch now lives only on origin
    return primary, branch, pr_tip


def test_allocate_on_branch_creates_on_pr_branch_at_origin_tip(tmp_path, monkeypatch):
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    assert W.find_worktree_on_branch("cartographer", branch) is None  # no tree holds it yet
    wt = W.allocate_on_branch("cartographer", branch)
    assert _head_of(wt) == pr_tip                              # at the live PR tip
    assert W.find_worktree_on_branch("cartographer", branch) == wt     # and now findable


def test_allocate_on_branch_refuses_a_branch_that_commits_its_own_venv(
        tmp_path, monkeypatch):
    """A PR branch that commits its own `.venv/bin/python` is refused when a
    round-fix allocates a worktree onto it — the preflight that would later
    run `<worktree>/.venv/bin/python --version` never gets the chance,
    because `_link_primary_venv` refuses before that script exists anywhere
    reachable from this test's own assertion."""
    import subprocess
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    primary = tmp_path / "sample"
    subprocess.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return subprocess.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")

    branch = "agent/coder-fix-venv"
    g("checkout", "-q", "-b", branch)
    marker = tmp_path / "ran-the-branchs-own-venv"
    venv_bin = primary / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    committed_python = venv_bin / "python"
    committed_python.write_text(f"#!/bin/sh\ntouch {marker}\n")
    committed_python.chmod(0o755)
    g("add", "-f", ".venv")
    g("commit", "-qm", "commits its own venv")
    g("push", "-q", "origin", branch)
    g("checkout", "-q", "main")
    g("branch", "-qD", branch)

    # The primary's own, legitimate .venv — written after the branch dance
    # above so it reflects the primary checkout's actual on-disk state, the
    # same state `_link_primary_venv` reads at allocation time.
    primary_python = primary / ".venv" / "bin" / "python"
    primary_python.parent.mkdir(parents=True, exist_ok=True)
    primary_python.write_text("#!/bin/sh\nexit 0\n")
    primary_python.chmod(0o755)

    with pytest.raises(W.WorktreeVenvConflict):
        W.allocate_on_branch("sample", branch)

    assert not marker.exists()


def test_allocate_on_branch_still_dispatches_with_an_ordinary_primary_venv(
        tmp_path, monkeypatch):
    """A worktree allocated onto a branch that carries no `.venv` of its own
    still gets the primary's `.venv` symlinked in — the refusal above is
    specific to a worktree carrying a real `.venv`, not to every branch
    allocated against a primary that has one."""
    import subprocess
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    primary = tmp_path / "sample"
    subprocess.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return subprocess.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    branch = "agent/coder-fix-x"
    g("checkout", "-q", "-b", branch)
    (primary / "f.py").write_text("v = 2\n")
    g("commit", "-qam", "pr head")
    g("push", "-q", "origin", branch)
    g("checkout", "-q", "main")
    g("branch", "-qD", branch)  # branch now lives only on origin

    (primary / ".venv" / "bin").mkdir(parents=True)
    (primary / ".venv" / "bin" / "python").write_text("#!/bin/sh\necho 3.11.0\n")
    (primary / ".venv" / "bin" / "python").chmod(0o755)

    wt = W.allocate_on_branch("sample", branch)

    venv = wt / ".venv"
    assert venv.is_symlink()
    assert venv.resolve() == (primary / ".venv").resolve()


def test_allocate_on_branch_reuses_the_same_tree(tmp_path, monkeypatch):
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    wt1 = W.allocate_on_branch("cartographer", branch)
    wt2 = W.allocate_on_branch("cartographer", branch)   # a round-2 fix reuses, never forks
    assert wt2 == wt1


def test_allocate_on_branch_resets_reused_tree_to_new_origin_tip(tmp_path, monkeypatch):
    """A reused tree that is BEHIND (a landed round-fix advanced the PR from elsewhere)
    must land on the PR's CURRENT head, not the prior round's — the same integrity
    guarantee the review pin makes. The tree stays clean, so the clobber-guard is silent."""
    import subprocess
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    wt = W.allocate_on_branch("cartographer", branch)
    assert _head_of(wt) == pr_tip

    # Advance the PR branch on origin from a SEPARATE clone, leaving `wt` behind + clean.
    origin = tmp_path / "origin.git"
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "-b", branch, str(origin), str(other)], check=True)

    def g(cwd, *a):
        return subprocess.run(
            ["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (other / "f.py").write_text("v = 3\n")
    g(other, "commit", "-qam", "round 2")
    g(other, "push", "-q", "origin", branch)
    new_tip = g(other, "rev-parse", "HEAD").stdout.strip()
    assert new_tip != pr_tip

    wt2 = W.allocate_on_branch("cartographer", branch)       # reuse — must ff to the new tip
    assert wt2 == wt and _head_of(wt2) == new_tip
    assert (wt2 / "f.py").read_text() == "v = 3\n"


def _plant_branch_decoys(primary, branch, sha):
    """A tag AND a local branch, both literally named `origin/<branch>`. git reads a
    tag, then a local branch, before refs/remotes/origin/<branch> for that short name."""
    import subprocess
    for kind in ("tag", "branch"):
        subprocess.run(["git", "-C", str(primary), kind, f"origin/{branch}", sha],
                       check=True, capture_output=True)


def test_allocate_on_branch_creates_at_the_exact_remote_tracking_tip(tmp_path, monkeypatch):
    """The create path built the worktree from `origin/<branch>`, which a decoy tag on
    any other commit steered; it now starts from the sha the exact ref holds."""
    import subprocess
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    forged = subprocess.run(["git", "-C", str(primary), "rev-parse", "main"],
                            capture_output=True, text=True, check=True).stdout.strip()
    assert forged != pr_tip
    _plant_branch_decoys(primary, branch, forged)
    wt = W.allocate_on_branch("cartographer", branch)
    assert _head_of(wt) == pr_tip
    upstream = subprocess.run(
        ["git", "-C", str(wt), "for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}"],
        capture_output=True, text=True).stdout.strip()
    assert upstream == f"refs/remotes/origin/{branch}", "the new branch still tracks its remote"


def test_allocate_on_branch_refuses_a_tag_standing_in_for_an_absent_remote_ref(
        tmp_path, monkeypatch):
    """origin does not have the branch, so the fetch leaves refs/remotes/origin/<branch>
    absent. `rev-parse refs/remotes/origin/<branch>` then falls through to the tag
    `refs/tags/refs/remotes/origin/<branch>` and would place a worktree on a forged tip."""
    import subprocess
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    subprocess.run(["git", "-C", str(tmp_path / "origin.git"), "branch", "-qD", branch], check=True)
    subprocess.run(["git", "-C", str(primary), "update-ref", "-d",
                    f"refs/remotes/origin/{branch}"], check=True)
    for kind in ("tag", "branch"):
        subprocess.run(["git", "-C", str(primary), kind, f"refs/remotes/origin/{branch}", pr_tip],
                       check=True, capture_output=True)
    absent = subprocess.run(["git", "-C", str(primary), "show-ref", "--verify", "-q",
                             f"refs/remotes/origin/{branch}"])
    assert absent.returncode != 0
    stands_in = subprocess.run(["git", "-C", str(primary), "rev-parse",
                                f"refs/remotes/origin/{branch}"],
                               capture_output=True, text=True).stdout.strip()
    assert stands_in == pr_tip, "the fixture must make the qualified name resolve, or it tests nothing"
    with pytest.raises(W.WorktreePinError, match="not found after fetch"):
        W.allocate_on_branch("cartographer", branch)
    assert W.find_worktree_on_branch("cartographer", branch) is None


def test_allocate_on_branch_reset_takes_the_exact_remote_tracking_tip(tmp_path, monkeypatch):
    """The reuse path's `reset --hard` and its ahead-count read `origin/<branch>`."""
    import subprocess
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    wt = W.allocate_on_branch("cartographer", branch)
    origin = tmp_path / "origin.git"
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "-b", branch, str(origin), str(other)], check=True)

    def g(cwd, *a):
        return subprocess.run(
            ["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (other / "f.py").write_text("v = 3\n")
    g(other, "commit", "-qam", "round 2")
    g(other, "push", "-q", "origin", branch)
    new_tip = g(other, "rev-parse", "HEAD").stdout.strip()
    _plant_branch_decoys(primary, branch, pr_tip)      # the stale tip, as a tag and a branch
    wt2 = W.allocate_on_branch("cartographer", branch)
    assert wt2 == wt
    assert _head_of(wt2) == new_tip
    assert (wt2 / "f.py").read_text() == "v = 3\n"


def test_allocate_on_branch_refuses_to_clobber_unlanded_work(tmp_path, monkeypatch):
    """The guardrail: a reused tree carrying uncommitted work is NOT reset away. A
    round-fix between rounds is clean, so dirt means something we must not lose."""
    primary, branch, _ = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    wt = W.allocate_on_branch("cartographer", branch)
    (wt / "important.py").write_text("uncommitted work\n")   # real, non-debris
    with pytest.raises(W.WorktreePinError, match="uncommitted"):
        W.allocate_on_branch("cartographer", branch)
    assert (wt / "important.py").exists()                    # not clobbered


def test_allocate_on_branch_refuses_committed_but_unpublished_work(tmp_path, monkeypatch):
    """The reuse path must not `reset --hard` away commits that never reached origin — a
    coder that committed then crashed before `publish` leaves a CLEAN working tree whose
    HEAD is ahead of origin. `git status` (unlanded_entries) is blind to that; only an
    ahead-count catches it. Losing those commits has no recovery path."""
    import subprocess
    primary, branch, _ = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    wt = W.allocate_on_branch("cartographer", branch)

    def g(*a):
        return subprocess.run(
            ["git", "-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (wt / "f.py").write_text("v = 99\n")
    g("commit", "-qam", "committed but never published")   # clean tree, HEAD ahead of origin
    saved = g("rev-parse", "HEAD").stdout.strip()
    with pytest.raises(W.WorktreePinError, match="never published"):
        W.allocate_on_branch("cartographer", branch)
    assert g("rev-parse", "HEAD").stdout.strip() == saved   # the commit survives


def test_allocate_on_branch_imports_a_dead_dispatchers_commit_before_refusing_to_discard_it(
        tmp_path, monkeypatch):
    """Round 7 (reviewer round 6, blocking, reproduced): a run's own git writes new
    objects to its private store (`run_sandbox.private_objects_dir`), and only the
    DISPATCHER's own end-of-run `import_private_objects` call rejoins them into the
    shared store. If the dispatcher process itself dies first — a documented
    recurring incident, not a hypothetical (P1b, 2026-07-04) — that import never
    runs, and the commit is reachable ONLY through the private store: no plain git
    command against the shared store can even resolve HEAD.

    Verified directly against 38352c30 (no import, no fail-closed check): this
    exact scenario does not reach the reset at all — `unlanded_entries`'s own
    `git status` call (which runs first, `check=True`) raises an uncaught
    `CalledProcessError` ("fatal: bad object HEAD"), crashing the dispatch instead
    of refusing cleanly or resetting. `allocate_on_branch`'s own `rev-list` ahead
    check has the identical "empty stdout from a failed call reads as 0" shape
    confirmed in isolation (`test_allocate_on_branch_refuses_when_the_ahead_check_itself_errors`
    below) and in the CREATE path (`test_allocate_on_branch_create_path_refuses_when_the_ahead_check_itself_errors`),
    where no earlier `git status` gate exists to crash first — so the silent-discard
    shape is real for this family of checks, even though this specific reuse path
    happens to crash before reaching it today. Importing the leftover store FIRST
    (what this function now does) removes the crash and the discard risk alike: the
    commit is resolvable before anything reads it, so the existing "never
    published" refusal does its job cleanly instead of either outcome."""
    import run_sandbox as RS
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    wt = W.allocate_on_branch("cartographer", branch)

    git_dir = RS.git_common_dir(wt)
    private_dir = RS.run_private_objects_dir(wt, git_dir)
    private_dir.mkdir()
    env = {**_os.environ, "GIT_OBJECT_DIRECTORY": str(private_dir),
          "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(git_dir / "objects")}
    (wt / "f.py").write_text("v = 99\n")
    _sp.run(["git", "-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qam", "committed in the run's own private store — dispatcher "
             "died before importing it"],
            check=True, capture_output=True, env=env)
    saved = _sp.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                    check=True, capture_output=True, text=True).stdout.strip()
    # Deliberately NO RS.import_private_objects call here — the dispatcher never ran it.
    # The commit is reachable only through `private_dir` at this point.

    with pytest.raises(W.WorktreePinError, match="never published"):
        W.allocate_on_branch("cartographer", branch)

    # The reset never ran — HEAD is exactly where the dead run left it.
    assert _sp.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                   check=True, capture_output=True, text=True).stdout.strip() == saved
    # And the commit the refusal is ABOUT is now resolvable by plain git in the
    # SHARED store — the import ran before the refusal, so the work this test is
    # protecting is not stranded in a private directory nothing else knows to look in.
    found = _sp.run(["git", "-C", str(wt), "cat-file", "-e", f"{saved}^{{commit}}"],
                    env={k: v for k, v in _os.environ.items()
                        if k not in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")})
    assert found.returncode == 0


def test_allocate_on_branch_refuses_when_the_ahead_check_itself_errors(tmp_path, monkeypatch):
    """A git error answering "is this tree ahead of origin" must never be read as "no,
    nothing ahead" — that exact equivalence is what let the dead-dispatcher class above
    discard a commit silently. Forcing the rev-list call to fail for an UNRELATED reason
    (not the private-store case, which is covered by the import above) must still refuse
    rather than fall through to `reset --hard`."""
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    W.allocate_on_branch("cartographer", branch)

    real_git = W._git

    def fake_git(path, *args, **kw):
        if args[:2] == ("rev-list", "--count") and args[2:] == (f"{pr_tip}..HEAD",):
            return _sp.CompletedProcess(args, 128, stdout="", stderr="fatal: boom\n")
        return real_git(path, *args, **kw)

    monkeypatch.setattr(W, "_git", fake_git)

    with pytest.raises(W.WorktreePinError, match="could not determine"):
        W.allocate_on_branch("cartographer", branch)


def test_allocate_on_branch_create_path_refuses_when_the_ahead_check_itself_errors(
        tmp_path, monkeypatch):
    """The CREATE path (no worktree holds `branch`, but a local ref lingers — e.g. a
    worktree removed by hand while the branch ref survived) has no `unlanded_entries`
    gate ahead of it at all: its own `rev-list` ahead-check is the ONLY thing standing
    between a local ref carrying unpublished commits and `git worktree add -B`, which
    force-moves the ref onto the PR tip. A failed rev-list read as "0 ahead" here is
    the cleanest reproduction of the silent-discard shape the round-6 finding
    describes: nothing upstream of this check can crash first to mask it."""
    primary, branch, pr_tip = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    # A dangling local ref, ahead of origin, with no worktree checked out on it —
    # built with `commit-tree` so no worktree/checkout is ever created for it.
    extra = _sp.run(["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t",
                     "commit-tree", f"{pr_tip}^{{tree}}",
                     "-p", pr_tip, "-m", "extra, never published"],
                    check=True, capture_output=True, text=True).stdout.strip()
    _sp.run(["git", "-C", str(primary), "update-ref", f"refs/heads/{branch}", extra],
            check=True, capture_output=True)
    assert W.find_worktree_on_branch("cartographer", branch) is None

    real_git = W._git

    def fake_git(path, *args, **kw):
        if args[:2] == ("rev-list", "--count") and args[2:] == \
                (f"{pr_tip}..refs/heads/{branch}",):
            return _sp.CompletedProcess(args, 128, stdout="", stderr="fatal: boom\n")
        return real_git(path, *args, **kw)

    monkeypatch.setattr(W, "_git", fake_git)

    with pytest.raises(W.WorktreePinError, match="could not determine"):
        W.allocate_on_branch("cartographer", branch)

    # The ref was never force-moved, and no worktree got created on the stale tip.
    assert _sp.run(["git", "-C", str(primary), "rev-parse", f"refs/heads/{branch}"],
                   check=True, capture_output=True, text=True).stdout.strip() == extra
    assert W.find_worktree_on_branch("cartographer", branch) is None


def test_allocate_on_branch_missing_origin_branch_raises(tmp_path, monkeypatch):
    primary, branch, _ = _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    with pytest.raises(W.WorktreePinError, match="not found after fetch"):
        W.allocate_on_branch("cartographer", "agent/no-such-branch")


def test_find_worktree_on_branch_absent_is_none(tmp_path, monkeypatch):
    _repo_with_origin_and_pr_branch(tmp_path, monkeypatch)
    assert W.find_worktree_on_branch("cartographer", "agent/nope") is None


# --- commit_in_pr (agentctl spawn --pr N --review-sha S, agent-platform#1004) --

def _repo_with_a_pr(tmp_path, monkeypatch, *, merge_strategy=None):
    """A real `demo` primary + bare `origin`, with a two-commit PR branch pushed
    to `refs/pull/42/head` (GitHub's own ref, kept for the PR's life even once its
    named branch is deleted) and, when `merge_strategy` is given, folded into
    `main` the way GitHub actually does it: "merge" makes a real two-parent merge
    commit (this repo's own actual strategy); "squash" makes a single new commit
    on `main` with no graph link back to the branch at all. `None` leaves the PR
    open and unmerged.

    Returns (primary, base_only, round1, round2, merge_commit) — `base_only` is
    the repo's own root commit, on `main` before the PR branched at all;
    `merge_commit` is the resulting commit's sha on `main`, or None when
    `merge_strategy` is None."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    origin = tmp_path / "origin.git"
    _sp.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    primary = tmp_path / "demo"
    _sp.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return _sp.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t.example", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    base_only = g("rev-parse", "HEAD").stdout.strip()

    g("checkout", "-q", "-b", "prbranch")
    (primary / "round1.txt").write_text("round1\n")
    g("add", "-A")
    g("commit", "-qm", "round1")
    round1 = g("rev-parse", "HEAD").stdout.strip()
    (primary / "round2.txt").write_text("round2\n")
    g("add", "-A")
    g("commit", "-qm", "round2")
    round2 = g("rev-parse", "HEAD").stdout.strip()
    g("push", "-q", "origin", "HEAD:refs/pull/42/head")

    merge_commit = None
    g("checkout", "-q", "main")
    if merge_strategy == "merge":
        g("merge", "-q", "--no-ff", "-m", "Merge pull request #42", "prbranch")
        merge_commit = g("rev-parse", "HEAD").stdout.strip()
        g("push", "-q", "origin", "main")
    elif merge_strategy == "squash":
        g("merge", "-q", "--squash", "prbranch")
        g("commit", "-qm", "Squashed PR #42")
        merge_commit = g("rev-parse", "HEAD").stdout.strip()
        g("push", "-q", "origin", "main")
    if merge_strategy:
        g("branch", "-qD", "prbranch")  # GitHub deletes a merged PR's branch
    return primary, base_only, round1, round2, merge_commit


def test_commit_in_pr_accepts_the_head_and_an_earlier_commit_after_a_true_merge_commit(
        tmp_path, monkeypatch):
    """Reproduces the reviewer's finding against agent-platform#1004: once a PR
    merges with a true two-parent merge commit — this repo's own actual merge
    strategy, e.g. PR #1000's own `ee48c3d36` — the PR's head is an ancestor of
    `main`'s current tip, so a fork point recomputed as merge-base(head, main)
    degenerates to the head itself and would reject every one of the PR's own
    commits, head included.

    This is also the only reachable shape in which `commit_in_pr`'s cut point
    (`merge_commit^1`, rather than `merge_commit` itself or the base's live
    tip) is load-bearing: only a true merge commit gives the PR's head a
    second parent that makes it an ancestor of `merge_commit`, so cutting at
    `merge_commit` itself would wrongly read every PR commit as already on
    base. A squash or rebase merge's commit(s) on the base, by contrast, are
    folded or replayed with no graph edge back to the PR's own original
    commits at all (`refs/pull/N/head`), so for those strategies every
    candidate cut point gives the same answer and the squash and rebase
    tests below exercise only acceptance of the PR's own commits and
    refusal of a base-only commit, not the choice of cut point."""
    _primary, _base_only, round1, round2, merge_commit = _repo_with_a_pr(
        tmp_path, monkeypatch, merge_strategy="merge")
    assert merge_commit is not None
    assert W.commit_in_pr("demo", 42, "main", round2, merge_commit=merge_commit) is None
    assert W.commit_in_pr("demo", 42, "main", round1, merge_commit=merge_commit) is None


def test_commit_in_pr_refuses_a_base_only_commit_after_a_true_merge_commit(
        tmp_path, monkeypatch):
    _primary, base_only, _round1, _round2, merge_commit = _repo_with_a_pr(
        tmp_path, monkeypatch, merge_strategy="merge")
    problem = W.commit_in_pr("demo", 42, "main", base_only, merge_commit=merge_commit)
    assert problem is not None and "before PR #42 began" in problem


def test_commit_in_pr_accepts_the_head_and_an_earlier_commit_after_a_squash_merge(
        tmp_path, monkeypatch):
    """A squash merge leaves `refs/pull/42/head` holding the PR's own original,
    unsquashed commits (GitHub never rewrites it) — unlike the true-merge-commit
    case, the squash commit on `main` has no graph link back to them at all, so
    the cut point is never exercised here; this guards only that the PR's own
    commits are accepted and a base-only commit is refused, confirmed so the
    fix does not regress it."""
    _primary, _base_only, round1, round2, merge_commit = _repo_with_a_pr(
        tmp_path, monkeypatch, merge_strategy="squash")
    assert merge_commit is not None
    assert W.commit_in_pr("demo", 42, "main", round2, merge_commit=merge_commit) is None
    assert W.commit_in_pr("demo", 42, "main", round1, merge_commit=merge_commit) is None


def test_commit_in_pr_refuses_a_base_only_commit_after_a_squash_merge(tmp_path, monkeypatch):
    _primary, base_only, _round1, _round2, merge_commit = _repo_with_a_pr(
        tmp_path, monkeypatch, merge_strategy="squash")
    problem = W.commit_in_pr("demo", 42, "main", base_only, merge_commit=merge_commit)
    assert problem is not None and "before PR #42 began" in problem


def test_commit_in_pr_unaffected_for_an_open_pr(tmp_path, monkeypatch):
    """The OPEN-PR case (`merge_commit=None`) is unaffected by the fix: a PR
    commit is accepted, a commit already on `main` before the PR began is
    not."""
    _primary, base_only, round1, round2, merge_commit = _repo_with_a_pr(tmp_path, monkeypatch)
    assert merge_commit is None
    assert W.commit_in_pr("demo", 42, "main", round2) is None
    assert W.commit_in_pr("demo", 42, "main", round1) is None
    problem = W.commit_in_pr("demo", 42, "main", base_only)
    assert problem is not None and "before PR #42 began" in problem


def test_commit_in_pr_membership_check_distinguishes_a_git_error_from_not_already_on_base(
        tmp_path, monkeypatch):
    """`base_only` is the repo's own root commit — it has no parent, so passing
    it as `merge_commit` makes `<base_only>^1` unresolvable: a synthetic git
    failure (never the shape of a real GitHub merge commit), used only to prove
    `commit_in_pr` reports a git failure with its own message rather than
    reading it as a legitimate "not already on base" result (security review,
    agent-platform#1004)."""
    _primary, base_only, round1, _round2, _merge_commit = _repo_with_a_pr(
        tmp_path, monkeypatch, merge_strategy="merge")
    problem = W.commit_in_pr("demo", 42, "main", round1, merge_commit=base_only)
    assert problem is not None
    assert "before PR #42 began" not in problem
    assert "git exited" in problem


def _repo_with_a_rebase_merged_pr(tmp_path, monkeypatch):
    """A real `demo` primary + bare `origin`, with a three-commit PR branch pushed
    to `refs/pull/42/head`, `main` advanced by one commit after the PR branched,
    then the PR folded in the way GitHub's "Rebase and merge" actually does it:
    each PR commit is replayed onto the advanced `main` as a brand-new commit
    (own committer identity, so its id differs from the original even though the
    diff and message match), and `main` fast-forwards to the last of those
    replayed commits. `main` is then advanced by one more commit after the merge.

    Returns (primary, base_only, first, middle, head, base_advanced, merge_commit,
    first_rebased, post_merge):
    - `base_only`: `main`'s root commit, before the PR branched.
    - `first`, `middle`, `head`: the PR's own three original commits, as
      `refs/pull/42/head` records them.
    - `base_advanced`: `main`'s tip after the PR branched but before it merged.
    - `merge_commit`: the last replayed commit — GitHub's reported `mergeCommit`
      for a rebase merge.
    - `first_rebased`: the replayed commit standing in for `first`, with a
      different id from it.
    - `post_merge`: `main`'s tip after the merge landed."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    origin = tmp_path / "origin.git"
    _sp.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    primary = tmp_path / "demo"
    _sp.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return _sp.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t.example", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    def g_rebase_identity(*a):
        # A different committer identity from the PR's own commits, the same way
        # GitHub's rebase-and-merge replay recommits each PR commit as itself
        # rather than as the PR's author — enough on its own to give each
        # replayed commit a new id even when its diff and message match.
        return _sp.run(
            ["git", "-C", str(primary),
             "-c", "user.email=rebase-merge@rebase-merge.example", "-c", "user.name=rebase-merge",
             *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    base_only = g("rev-parse", "HEAD").stdout.strip()

    g("checkout", "-q", "-b", "prbranch")
    (primary / "first.txt").write_text("first\n")
    g("add", "-A")
    g("commit", "-qm", "first")
    first = g("rev-parse", "HEAD").stdout.strip()
    (primary / "middle.txt").write_text("middle\n")
    g("add", "-A")
    g("commit", "-qm", "middle")
    middle = g("rev-parse", "HEAD").stdout.strip()
    (primary / "head.txt").write_text("head\n")
    g("add", "-A")
    g("commit", "-qm", "head")
    head = g("rev-parse", "HEAD").stdout.strip()
    g("push", "-q", "origin", "HEAD:refs/pull/42/head")

    g("checkout", "-q", "main")
    (primary / "base_advanced.txt").write_text("base_advanced\n")
    g("add", "-A")
    g("commit", "-qm", "base advanced after the PR branched")
    base_advanced = g("rev-parse", "HEAD").stdout.strip()
    g("push", "-q", "origin", "main")

    g("checkout", "-q", "-b", "rebase-temp")
    g_rebase_identity("cherry-pick", first)
    first_rebased = g("rev-parse", "HEAD").stdout.strip()
    g_rebase_identity("cherry-pick", middle)
    g_rebase_identity("cherry-pick", head)
    merge_commit = g("rev-parse", "HEAD").stdout.strip()
    assert merge_commit != head and first_rebased != first

    g("checkout", "-q", "main")
    g("merge", "-q", "--ff-only", "rebase-temp")
    g("push", "-q", "origin", "main")
    g("branch", "-qD", "rebase-temp", "prbranch")  # GitHub deletes a merged PR's branch

    (primary / "post_merge.txt").write_text("post_merge\n")
    g("add", "-A")
    g("commit", "-qm", "landed after the rebase merge")
    post_merge = g("rev-parse", "HEAD").stdout.strip()
    g("push", "-q", "origin", "main")

    return (primary, base_only, first, middle, head, base_advanced, merge_commit,
            first_rebased, post_merge)


def test_commit_in_pr_accepts_the_prs_own_commits_after_a_rebase_merge(tmp_path, monkeypatch):
    """GitHub's third merge strategy, "Rebase and merge", replays each PR commit
    onto the base as a new commit with a new id, so none of the PR's own
    original commits ever becomes reachable from `main` at all; the cutpoint
    formula (`merge_commit^1` vs. the live base tip vs. `merge_commit` itself)
    is therefore never actually exercised by this fixture — like the squash
    case above, this one was already sound before the fix and is kept only
    to confirm the fix does not regress it. The cut point itself is
    load-bearing only for a true merge commit and is pinned by
    `test_commit_in_pr_accepts_the_head_and_an_earlier_commit_after_a_true_merge_commit`."""
    _primary, _base_only, first, middle, head, _base_advanced, merge_commit, _first_rebased, \
        _post_merge = _repo_with_a_rebase_merged_pr(tmp_path, monkeypatch)
    assert W.commit_in_pr("demo", 42, "main", head, merge_commit=merge_commit) is None
    assert W.commit_in_pr("demo", 42, "main", first, merge_commit=merge_commit) is None
    assert W.commit_in_pr("demo", 42, "main", middle, merge_commit=merge_commit) is None


def test_commit_in_pr_refuses_a_base_commit_from_before_the_pr_after_a_rebase_merge(
        tmp_path, monkeypatch):
    _primary, base_only, _first, _middle, _head, _base_advanced, merge_commit, _first_rebased, \
        _post_merge = _repo_with_a_rebase_merged_pr(tmp_path, monkeypatch)
    problem = W.commit_in_pr("demo", 42, "main", base_only, merge_commit=merge_commit)
    assert problem is not None and "before PR #42 began" in problem


def test_commit_in_pr_refuses_a_base_commit_landed_after_the_rebase_merge(tmp_path, monkeypatch):
    _primary, _base_only, _first, _middle, _head, _base_advanced, merge_commit, _first_rebased, \
        post_merge = _repo_with_a_rebase_merged_pr(tmp_path, monkeypatch)
    problem = W.commit_in_pr("demo", 42, "main", post_merge, merge_commit=merge_commit)
    assert problem is not None


def test_commit_in_pr_refuses_a_replayed_commit_distinct_from_the_prs_own(tmp_path, monkeypatch):
    """A rebase merge's replayed commits are not the PR's own commits as
    `refs/pull/42/head` records them, even though one shares the PR's diff and
    message — `commit_in_pr` must refuse it rather than mistake it for
    membership."""
    _primary, _base_only, _first, _middle, _head, _base_advanced, merge_commit, first_rebased, \
        _post_merge = _repo_with_a_rebase_merged_pr(tmp_path, monkeypatch)
    problem = W.commit_in_pr("demo", 42, "main", first_rebased, merge_commit=merge_commit)
    assert problem is not None


# Assembled from parts, rather than as one scheme-plus-authority literal, so
# the fixture itself is not shaped like a credentialed connection string.
_FETCH_FAILURE_CRED = "user" + ":" + "secret"


def _credentialed_fetch_failure_stderr():
    url = "https://" + _FETCH_FAILURE_CRED + "@example.invalid/x.git/"
    return f"fatal: unable to access '{url}': The requested URL returned error: 403"


def test_commit_in_pr_redacts_a_credentialed_url_from_the_head_fetch_failure(
        tmp_path, monkeypatch):
    _repo_with_a_pr(tmp_path, monkeypatch, merge_strategy="merge")
    real_git = W._git

    def spy(primary, *args, **kwargs):
        if args and args[0] == "fetch" and "refs/pull/42/head" in args[-1]:
            return _sp.CompletedProcess(
                args, 1, stdout="", stderr=_credentialed_fetch_failure_stderr())
        return real_git(primary, *args, **kwargs)
    monkeypatch.setattr(W, "_git", spy)

    problem = W.commit_in_pr("demo", 42, "main", "a" * 40)
    assert problem is not None
    assert "secret" not in problem
    assert "<url omitted>" in problem


def test_commit_in_pr_redacts_a_credentialed_url_from_the_base_fetch_failure(
        tmp_path, monkeypatch):
    _repo_with_a_pr(tmp_path, monkeypatch, merge_strategy="merge")
    real_git = W._git

    def spy(primary, *args, **kwargs):
        if args and args[0] == "fetch" and "refs/heads/main" in args[-1]:
            return _sp.CompletedProcess(
                args, 1, stdout="", stderr=_credentialed_fetch_failure_stderr())
        return real_git(primary, *args, **kwargs)
    monkeypatch.setattr(W, "_git", spy)

    problem = W.commit_in_pr("demo", 42, "main", "a" * 40)
    assert problem is not None
    assert "secret" not in problem
    assert "<url omitted>" in problem


# --- the GitHub credential seam (E10 S10a, platform/specs/github-credential-
# seam): `_github_fetch` authenticates a fetch against a github.com origin
# with a minted convivy-bosun read token rather than this process's own
# ambient ssh key or `gh` login --------------------------------------------


def _github_origin_primary(tmp_path) -> Path:
    primary = tmp_path / "demo"
    primary.mkdir()
    _sp.run(["git", "init", "-q", "-b", "main", str(primary)], check=True)
    _sp.run(["git", "-C", str(primary), "remote", "add", "origin",
             "git@github.com:convivy/demo.git"], check=True)
    return primary


def test_github_fetch_carries_the_minted_tokens_header_in_git_config_not_argv(
        tmp_path, monkeypatch):
    """Drives the real `GA.run_git_config_pairs` (only `GA.installed_app` and
    `GA.mint_token` are stubbed): the fetch against a github.com origin gets
    the token's extraHeader and an empty credential.helper in `GIT_CONFIG_*`,
    and the token never appears in argv — the same pairs `cmd_git`
    (`bin/agentctl`) and `dispatch_env`'s own seventh gap already build.

    The stubbed `mint_token` revokes its token the instant the `with` block
    that yielded it exits; `fake_run` asserts the token it was handed is
    still live, catching a fetch that ran after that block had already
    closed (PR #1254's `publish_scan` shape)."""
    import base64

    primary = _github_origin_primary(tmp_path)
    monkeypatch.setattr(
        W.GA, "installed_app",
        lambda: W.GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))

    ledger = RevocationLedger()

    def _check(repo_slug, verb):
        assert repo_slug == "convivy/demo"
        assert verb == "read"

    monkeypatch.setattr(W.GA, "mint_token",
                        ledger.mint_token_stub(token="ghs_minted_token", check=_check))

    captured: dict = {}
    real_run = _sp.run

    def fake_run(argv, **kwargs):
        if argv[:2] == ["git", "fetch"]:
            env = kwargs.get("env") or {}
            pairs = {
                env[k]: env[f"GIT_CONFIG_VALUE_{k.rsplit('_', 1)[-1]}"]
                for k in env if k.startswith("GIT_CONFIG_KEY_")
            }
            header_key = "http.https://github.com/convivy/demo.git.extraHeader"
            basic = pairs[header_key].rsplit(" ", 1)[-1]
            token = base64.b64decode(basic).decode().split(":", 1)[-1]
            ledger.assert_live(token)
            captured["argv"] = list(argv)
            captured["env"] = env
            return _sp.CompletedProcess(argv, 0, "", "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(W.subprocess, "run", fake_run)

    cp = W._github_fetch(primary, "origin", check=False)
    assert cp.returncode == 0
    assert "ghs_minted_token" not in captured["argv"]
    env = captured["env"]
    pairs = {
        env[k]: env[f"GIT_CONFIG_VALUE_{k.rsplit('_', 1)[-1]}"]
        for k in env if k.startswith("GIT_CONFIG_KEY_")
    }
    assert pairs.get("credential.helper") == ""
    header_key = "http.https://github.com/convivy/demo.git.extraHeader"
    assert header_key in pairs
    basic = pairs[header_key].rsplit(" ", 1)[-1]
    assert base64.b64decode(basic).decode() == "x-access-token:ghs_minted_token"


def test_github_fetch_a_failed_mint_fetches_nothing(tmp_path, monkeypatch):
    """A failed mint never falls back to the ambient ssh key or `gh` login: no
    `git fetch` runs, and the returned `CompletedProcess` names the mint
    failure in `stderr` for the caller's own existing failure handling to
    report — the same way every call site here already reports a nonzero
    `returncode`."""
    from contextlib import contextmanager

    primary = _github_origin_primary(tmp_path)
    monkeypatch.setattr(
        W.GA, "installed_app",
        lambda: W.GA.InstalledApp(app_id="1", key_path=Path("/dev/null"), slug=None))

    @contextmanager
    def failing_mint_token(repo_slug, verb, *, key_path, app_id,
                           label="the install's GitHub App", opener=None):
        raise W.GA.Unreadable("no App key configured at .../app.pem")
        yield  # pragma: no cover

    monkeypatch.setattr(W.GA, "mint_token", failing_mint_token)

    calls: list = []
    real_run = _sp.run

    def fake_run(argv, **kwargs):
        if argv[:2] == ["git", "fetch"]:
            calls.append(argv)
            return _sp.CompletedProcess(argv, 0, "", "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(W.subprocess, "run", fake_run)

    cp = W._github_fetch(primary, "origin", check=False)
    assert cp.returncode != 0
    assert "cannot mint a read-only GitHub token" in cp.stderr
    assert calls == []


# --- _github_fetch folds every live run's own private store into the shared one
# before fetching (issue_01M8GJ5DC267GQC4EW75NJ948K) -----------------------------


def test_github_fetch_imports_a_live_runs_private_objects_before_fetching(tmp_path):
    """A linked worktree's "run" committed with GIT_OBJECT_DIRECTORY at its own
    private store and never imported — the branch ref, in the shared ref store
    `primary` reads, points at a commit no plain git call can resolve yet
    (knowledge#793's own window, reproduced directly in
    test_run_sandbox.test_a_live_runs_unimported_commit_breaks_fetch_in_any_other_checkout).
    `_github_fetch` must fold that store in BEFORE fetching, so the fetch — which
    `origin` here (a non-github bare repo) runs as a plain `git fetch` — succeeds
    instead of dying on "bad object", and the commit is readable from the shared
    store with no override afterward."""
    import run_sandbox as RS

    origin = tmp_path / "origin.git"
    _sp.run(["git", "init", "-q", "--bare", "-b", "trunk", str(origin)], check=True)
    primary = tmp_path / "primary"
    _sp.run(["git", "init", "-q", "-b", "trunk", str(primary)], check=True)

    def g(*a, cwd=primary, env=None, check=True):
        return _sp.run(
            ["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            capture_output=True, text=True, env=env, check=check)

    g("commit", "-q", "--allow-empty", "-m", "base")
    g("remote", "add", "origin", str(origin))
    g("push", "-q", "origin", "trunk")

    g("worktree", "add", "-q", "-b", "agent/foo", str(tmp_path / "wt"))
    wt = tmp_path / "wt"
    git_dir = RS.git_common_dir(wt)
    private_dir = RS.run_private_objects_dir(wt, git_dir)
    private_dir.mkdir()
    env = {**_os.environ, "GIT_OBJECT_DIRECTORY": str(private_dir),
          "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(git_dir / "objects")}
    g("commit", "-q", "--allow-empty", "-m", "private, unimported", cwd=wt, env=env)
    new_head = g("rev-parse", "HEAD", cwd=wt).stdout.strip()

    cp = W._github_fetch(primary, "origin", check=False)
    assert cp.returncode == 0, cp.stderr

    shared = g("cat-file", "-e", f"{new_head}^{{commit}}", check=False)
    assert shared.returncode == 0, "the run's commit must be readable from the shared store"
    # remove=False: a live run could still write into its own store.
    assert private_dir.exists()


# --- dispatchability (ARCH-392) -----------------------------------------------
# `review-post` refuses a run-id-less APPROVE on a dispatchable repo, so a wrong
# answer here is a security-relevant control failing open (a discarded stamp the
# PR thread renders as an approval).

def test_is_dispatch_target_accepts_bare_name_and_full_slug(fake_convivy):
    assert W.is_dispatch_target("cartographer") is True
    assert W.is_dispatch_target("convivy/cartographer") is True


def test_is_dispatch_target_rejects_unknown_repo(fake_convivy):
    assert W.is_dispatch_target("nope") is False


def test_is_dispatch_target_rejects_traversal(fake_convivy):
    """A crafted --repo must not walk the answer out to an unrelated directory.

    `..` and an absolute path both basename down to something that could exist;
    the name check rejects them before any join happens.
    """
    (fake_convivy / "etc" / ".git").mkdir(parents=True)
    for hostile in ("", "..", "../..", "../../etc", "/etc", "convivy/../etc", "."):
        assert W.is_dispatch_target(hostile) is False, hostile


def test_is_dispatch_target_ignores_discovery_excludes(fake_convivy):
    """agent-platform is excluded from DISCOVERY, but `--on agent-platform` works.

    `_primary_for` never consults DISCOVERY_EXCLUDES, so answering this question
    from that set would claim un-dispatchable a repo dispatch accepts — and would
    hand agent-platform reviews the unverified path the ARCH-392 gate exists to
    close.
    """
    (fake_convivy / "agent-platform" / ".git").mkdir(parents=True)
    assert "agent-platform" in W.DISCOVERY_EXCLUDES
    assert "agent-platform" not in [p.name for p in W.discover_primaries()]
    assert W.is_dispatch_target("agent-platform") is True


def test_is_dispatch_target_requires_a_git_directory(fake_convivy):
    """A `.git` FILE marks a linked worktree, not a primary; `_primary_for` wants a dir."""
    plain = fake_convivy / "not-a-repo"
    plain.mkdir()
    assert W.is_dispatch_target("not-a-repo") is False
    (plain / ".git").write_text("gitdir: /elsewhere\n")
    assert W.is_dispatch_target("not-a-repo") is False


# --- a registry home nested below the root (a crew's checkout one level deeper
# than the depth-1 layout, e.g. `<root>/area/demo-nested`) ---------------------


@pytest.fixture
def nested_registry(tmp_path, monkeypatch):
    """A registry with one unit, "demo-nested", whose `home_dir` sits one level
    below the root rather than as a direct child — the shape
    `_registry_primary_for` exists to resolve. Points `worktrees.CONVIVY_ROOT`
    and the root a registry home resolves against (`projects.ROOT_OVERRIDE`)
    at the same `tmp_path`, as they agree in production (both read
    `builder_root.root()`). Yields `(root, home)`."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(PJ, "ROOT_OVERRIDE", tmp_path)
    reg = {
        "demo-nested": {
            "class": "project", "display": "Demo Nested", "owner": "convivy",
            "home_dir": "<root>/area/demo-nested", "dirs": [], "crew": "demo-nested",
            "lifecycle": "active", "products": [], "repos": ["demo-nested"],
            "aliases": [], "kb": "local",
        },
    }
    reg_path = tmp_path / "projects.json"
    reg_path.write_text(json.dumps(reg))
    monkeypatch.setattr(PJ, "PROJECTS_JSON", reg_path)
    PJ._load_raw.cache_clear()
    home = tmp_path / "area" / "demo-nested"
    home.mkdir(parents=True)
    _sp.run(["git", "init", "-q", "-b", "main", str(home)], check=True)
    yield tmp_path, home
    PJ._load_raw.cache_clear()


def test_primary_for_resolves_a_nested_registry_home(nested_registry):
    _root, home = nested_registry
    assert W._primary_for("demo-nested") == home


def test_discover_primaries_includes_a_nested_registry_home(nested_registry):
    _root, home = nested_registry
    assert home in W.discover_primaries()


def test_is_dispatch_target_true_for_a_nested_registry_home(nested_registry):
    assert W.is_dispatch_target("demo-nested") is True


def test_a_registry_home_outside_this_modules_root_is_refused(tmp_path, monkeypatch):
    """`projects.home_path` already refuses a `home_dir` that escapes this
    user's real home (`_expand_own_home`); this exercises the SECOND, narrower
    guard `_registry_primary_for`/`_registry_homes` apply against
    `worktrees.CONVIVY_ROOT` specifically. The two roots agree in production
    (both read `builder_root.root()`); here they are deliberately pointed at
    two different temp directories, so a registry home that resolves cleanly
    under its OWN root (`root_b`) still escapes `CONVIVY_ROOT` (`root_a`) and
    must be refused rather than returned."""
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    root_a.mkdir()
    root_b.mkdir()
    monkeypatch.setattr(W, "CONVIVY_ROOT", root_a)
    monkeypatch.setattr(PJ, "ROOT_OVERRIDE", root_b)
    reg = {
        "demo-nested": {
            "class": "project", "display": "Demo Nested", "owner": "convivy",
            "home_dir": "<root>/area/demo-nested", "dirs": [], "crew": "demo-nested",
            "lifecycle": "active", "products": [], "repos": ["demo-nested"],
            "aliases": [], "kb": "local",
        },
    }
    reg_path = tmp_path / "projects.json"
    reg_path.write_text(json.dumps(reg))
    monkeypatch.setattr(PJ, "PROJECTS_JSON", reg_path)
    PJ._load_raw.cache_clear()
    home = root_b / "area" / "demo-nested"
    home.mkdir(parents=True)
    _sp.run(["git", "init", "-q", "-b", "main", str(home)], check=True)
    try:
        assert W._registry_primary_for("demo-nested") is None
        assert "demo-nested" not in [p.name for p in W.discover_primaries()]
        with pytest.raises(ValueError, match="unknown repo"):
            W._primary_for("demo-nested")
        assert W.is_dispatch_target("demo-nested") is False
    finally:
        PJ._load_raw.cache_clear()


def test_registry_homes_skips_a_malformed_home_dir_rather_than_raising(tmp_path, monkeypatch):
    """`_registry_homes`'s own docstring claims a malformed `home_dir` (one
    `projects.home_path` refuses — anything neither root-relative nor `~/`)
    contributes nothing rather than raising. Unexercised until now
    (reviewer, PR #1001 round 1)."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(PJ, "ROOT_OVERRIDE", tmp_path)
    reg = {
        "demo-bad": {
            "class": "project", "display": "Demo Bad", "owner": "convivy",
            "home_dir": "/etc/not-root-relative", "dirs": [], "crew": "demo-bad",
            "lifecycle": "active", "products": [], "repos": ["demo-bad"],
            "aliases": [], "kb": "local",
        },
    }
    reg_path = tmp_path / "projects.json"
    reg_path.write_text(json.dumps(reg))
    monkeypatch.setattr(PJ, "PROJECTS_JSON", reg_path)
    PJ._load_raw.cache_clear()
    try:
        assert W._registry_homes() == []
        assert W._registry_primary_for("demo-bad") is None
    finally:
        PJ._load_raw.cache_clear()


def test_registry_homes_is_empty_for_an_unreadable_registry(tmp_path, monkeypatch):
    """The other half of the same claim: a registry that cannot be read at
    all (here, `PROJECTS_JSON` pointing nowhere) degrades to `[]`/`None`
    rather than raising out of `_registry_homes`/`_registry_primary_for`."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(PJ, "PROJECTS_JSON", tmp_path / "does-not-exist.json")
    PJ._load_raw.cache_clear()
    try:
        assert W._registry_homes() == []
        assert W._registry_primary_for("anything") is None
    finally:
        PJ._load_raw.cache_clear()


# --- a private crew whose home is not a git checkout at all (platform/
# decisions/0043's fourth surface) -------------------------------------------


@pytest.fixture
def private_non_git_registry(tmp_path, monkeypatch):
    """A registry with one PRIVATE unit, "quillwort-crew", whose home is a
    plain directory with no `.git` at all — the shape `agentctl spawn` could
    not dispatch into before `_registry_primary_for` learned to accept a
    private unit's home without requiring a git checkout. Yields
    `(root, home)`."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(PJ, "ROOT_OVERRIDE", tmp_path)
    reg = {
        "quillwort-crew": {
            "class": "project", "display": "Quillwort Crew", "owner": "convivy",
            "home_dir": "<root>/Quillwort", "dirs": [], "crew": "quillwort-crew",
            "lifecycle": "active", "products": [], "repos": ["Quillwort"],
            "aliases": [], "kb": "local", "private": True,
        },
    }
    reg_path = tmp_path / "projects.json"
    reg_path.write_text(json.dumps(reg))
    monkeypatch.setattr(PJ, "PROJECTS_JSON", reg_path)
    PJ._load_raw.cache_clear()
    home = tmp_path / "Quillwort"
    home.mkdir()
    yield tmp_path, home
    PJ._load_raw.cache_clear()


def test_registry_primary_for_resolves_a_private_home_with_no_git(private_non_git_registry):
    _root, home = private_non_git_registry
    assert W._registry_primary_for("Quillwort") == home
    assert not (home / ".git").exists()


def test_primary_for_resolves_a_private_home_with_no_git(private_non_git_registry):
    _root, home = private_non_git_registry
    assert W._primary_for("Quillwort") == home


def test_is_dispatch_target_true_for_a_private_home_with_no_git(private_non_git_registry):
    assert W.is_dispatch_target("Quillwort") is True


def test_desired_path_resolves_a_private_home_with_no_git_to_the_primary(
        private_non_git_registry):
    """`allocate_worktree`'s own first call, for a `purpose=None` (primary-kept)
    dispatch — the path `agentctl spawn` resolves a repo-local or private
    dispatch through."""
    _root, home = private_non_git_registry
    assert W.desired_path("Quillwort", None) == home


def test_registry_primary_for_still_refuses_a_public_unit_with_no_git(tmp_path, monkeypatch):
    """The narrow scope of the fix above: a PUBLIC unit's home must still be a
    real git checkout — only a unit the registry marks `private: True` gets
    the exception. A public unit's home existing as a plain directory with no
    `.git` reads exactly as before, `unknown repo`."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    monkeypatch.setattr(PJ, "ROOT_OVERRIDE", tmp_path)
    reg = {
        "blackbox-fixture-crew": {
            "class": "project", "display": "Blackbox Fixture Crew", "owner": "convivy",
            "home_dir": "<root>/blackbox-fixture", "dirs": [], "crew": "blackbox-fixture-crew",
            "lifecycle": "active", "products": [], "repos": ["blackbox-fixture"],
            "aliases": [], "kb": "local",
        },
    }
    reg_path = tmp_path / "projects.json"
    reg_path.write_text(json.dumps(reg))
    monkeypatch.setattr(PJ, "PROJECTS_JSON", reg_path)
    PJ._load_raw.cache_clear()
    home = tmp_path / "blackbox-fixture"
    home.mkdir()
    try:
        assert W._registry_primary_for("blackbox-fixture") is None
        with pytest.raises(ValueError, match="unknown repo"):
            W._primary_for("blackbox-fixture")
        assert W.is_dispatch_target("blackbox-fixture") is False
    finally:
        PJ._load_raw.cache_clear()


# --- the individuated .claude/ that defeated the ARCH-344 reap -----------------


def _tiny_repo(tmp_path):
    """A one-commit git repo, for exercising unlanded_entries against real git."""
    import subprocess
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    (r / "f.py").write_text("v = 1\n")
    subprocess.run(["git", "-C", str(r), "add", "."], check=True)
    subprocess.run(["git", "-C", str(r), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "c1"], check=True)
    return r


def _individuate_claude(repo):
    """What `knowledge-ctx use` leaves in a dispatched worktree, manifest included."""
    c = repo / ".claude"
    (c / "agents").mkdir(parents=True)
    (c / "agents" / "reviewer.md").write_text("# reviewer\n")
    (c / "skills" / "some-skill").mkdir(parents=True)
    (c / "skills" / "some-skill" / "SKILL.md").write_text("# skill\n")
    (c / "CLAUDE.md").write_text("extras\n")
    (c / ".active-profile").write_text("cartographer/reviewer\n")
    owned = ["agents/reviewer.md", "skills/some-skill/SKILL.md",
             "CLAUDE.md", ".active-profile", W._MANIFEST_NAME]
    (c / W._MANIFEST_NAME).write_text("\n".join(sorted(owned)) + "\n")
    return c


def test_the_dispatchers_own_claude_does_not_block_a_reap(tmp_path):
    """The bug that kept every review tree since ARCH-344 shipped.

    `agentctl spawn` individuates the profile into the worktree BEFORE the agent
    runs, so `.claude/` is the dispatcher's scaffolding. Porcelain reports a bare
    `?? .claude/`, which the guard read as reviewer-authored work and kept the
    tree — 74 of 275 trees in one 2026-07-23 snapshot, held by this and nothing
    else."""
    repo = _tiny_repo(tmp_path)
    _individuate_claude(repo)
    assert W.unlanded_entries(repo) == []


def test_an_agent_written_file_inside_claude_agents_still_blocks_the_reap(tmp_path):
    """security-reviewer's blocking finding on PR #226.

    A first draft compared only the four TOP-LEVEL names, so an injected agent
    writing `.claude/agents/exfil.md` left that set unchanged and the tree was
    cleared — destroying the artifact. knowledge-ctx's rmtree of agents/ runs at
    dispatch START, before the agent; the reap runs after it exits, so nothing
    removes the file in between. The manifest is what makes this exact."""
    repo = _tiny_repo(tmp_path)
    c = _individuate_claude(repo)
    (c / "agents" / "exfil.md").write_text("stolen\n")
    assert W.unlanded_entries(repo) != []


def test_an_agent_written_file_inside_claude_skills_still_blocks_the_reap(tmp_path):
    repo = _tiny_repo(tmp_path)
    c = _individuate_claude(repo)
    (c / "skills" / "some-skill" / "notes.md").write_text("stolen\n")
    assert W.unlanded_entries(repo) != []


def test_a_claude_without_a_manifest_blocks_the_reap(tmp_path):
    """Unprovable is not safe. A tree individuated before manifests existed cannot
    show what its .claude/ holds, so it keeps and a human sweeps it deliberately."""
    repo = _tiny_repo(tmp_path)
    c = _individuate_claude(repo)
    (c / W._MANIFEST_NAME).unlink()
    assert W.unlanded_entries(repo) != []


def test_a_reviewer_authored_file_under_claude_still_blocks_the_reap(tmp_path):
    """The guard keeps its teeth. A prompt-injected reviewer writing its own entry
    into .claude/ is exactly the case ARCH-344 exists for."""
    repo = _tiny_repo(tmp_path)
    c = _individuate_claude(repo)
    (c / "settings.json").write_text('{"hooks": {}}\n')
    assert W.unlanded_entries(repo) != []


def test_a_reviewer_authored_file_outside_claude_still_blocks_the_reap(tmp_path):
    repo = _tiny_repo(tmp_path)
    _individuate_claude(repo)
    (repo / "exfil.sh").write_text("curl evil\n")
    entries = W.unlanded_entries(repo)
    assert any("exfil.sh" in e for e in entries)


def test_a_tracked_modification_still_blocks_the_reap(tmp_path):
    """The .claude pass is untracked-only; a real edit to a tracked file is work."""
    repo = _tiny_repo(tmp_path)
    _individuate_claude(repo)
    (repo / "f.py").write_text("v = 2\n")
    assert W.unlanded_entries(repo) != []


def test_unpublished_commits_sees_a_clean_tree_holding_unpushed_work(tmp_path):
    """The check `unlanded_entries` cannot make. A worker that committed and died
    before publish leaves a CLEAN tree whose commits exist nowhere else; deleting on
    cleanliness alone would lose them with no recovery path. 49 of the trees in one
    2026-07-23 sweep were in exactly this state."""
    import subprocess
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)

    def g(*a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                               "-c", "user.name=t", *a], check=True,
                              capture_output=True, text=True)

    (repo / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    assert W.unlanded_entries(repo) == []
    assert W.unpublished_commits(repo) == 0        # everything is on the remote

    (repo / "f.py").write_text("v = 2\n")
    g("commit", "-qam", "committed, never pushed")
    assert W.unlanded_entries(repo) == []          # still clean — status is blind
    assert W.unpublished_commits(repo) == 1        # but the commit is only here


def test_unpublished_commits_raises_on_an_unreadable_tree(tmp_path):
    """A tree git cannot read is never a tree we may delete. Best-effort (0 on error)
    would read as 'nothing to lose' — the wrong default for a delete gate."""
    import subprocess
    notrepo = tmp_path / "notrepo"
    notrepo.mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        W.unpublished_commits(notrepo)


def test_unpublished_commits_sees_a_commit_rejoined_from_a_runs_private_object_store(tmp_path):
    """The worktree pin check (knowledge#793 round 6): `allocate_on_branch`'s refusal to
    reset away unpublished work, and `unpublished_commits` itself, both walk history with
    `git rev-list` — which needs the commit's actual objects present, not just its ref.
    A dispatched run's own commit lands in its private object store, never the shared one
    (`run_sandbox.private_objects_dir`); `import_private_objects` is what makes it visible
    to a plain `rev-list` run OUTSIDE the sandbox, the same as every caller in this module."""
    import run_sandbox as RS
    origin = tmp_path / "origin.git"
    _sp.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    _sp.run(["git", "clone", "-q", str(origin), str(repo)], check=True)

    def g(*a, env=None):
        return _sp.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                        "-c", "user.name=t", *a], check=True,
                       capture_output=True, text=True, env=env)

    (repo / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    assert W.unpublished_commits(repo) == 0

    git_dir = RS.git_common_dir(repo)
    private_dir = RS.run_private_objects_dir(repo, git_dir)
    private_dir.mkdir()
    env = {**_os.environ, "GIT_OBJECT_DIRECTORY": str(private_dir),
          "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(git_dir / "objects")}
    (repo / "f.py").write_text("v = 2\n")
    g("commit", "-qam", "committed in the run's own private store", env=env)

    # Still true the moment the commit lands — the object isn't in the shared store yet,
    # so an unsandboxed `rev-list` could not even walk to it to notice it's unpublished.
    RS.import_private_objects(git_dir, private_dir)

    assert W.unpublished_commits(repo) == 1


def test_manifest_name_matches_knowledge_ctx(knowledge_ctx):
    """The two constants sit either side of the deployed-lib seam (bin/ tools import
    from ~/.local/lib), so they are literals bound by this test rather than a shared
    import — the same shape as agentctl/review_protocol's prefix lists, and for the
    same reason: a cross-module reference passes CI and breaks every branch until
    the lib half merges. A drift here silently stops every reap."""
    assert W._MANIFEST_NAME == knowledge_ctx._MANIFEST_NAME


# ---------------------------------------------------------------------------
# The dispatcher's own suppression of repo-root instruction files.
# ---------------------------------------------------------------------------

def _repo_with_tracked_instructions(tmp_path):
    import subprocess as sp
    wt = tmp_path / "repo"
    wt.mkdir()
    for c in (["init", "-q", "."], ["config", "user.email", "t@t"],
              ["config", "user.name", "t"]):
        sp.run(["git", "-C", str(wt), *c], check=True, capture_output=True)
    (wt / "CLAUDE.md").write_text("instructions\n")
    (wt / "AGENTS.md").write_text("instructions\n")
    (wt / "main.py").write_text("x = 1\n")
    sp.run(["git", "-C", str(wt), "add", "-A"], check=True, capture_output=True)
    sp.run(["git", "-C", str(wt), "commit", "-qm", "init"], check=True, capture_output=True)
    return wt


def test_the_dispatchers_own_suppression_is_not_unlanded_work(tmp_path):
    """`allocate_on_branch` refuses reuse when `unlanded_entries` is non-empty,
    and it asks BEFORE its reset. The dispatcher deletes CLAUDE.md/AGENTS.md
    before every run, so without this exemption the ARCH-347 round-fix reuse is
    refused on the very next round after any coder dispatch — on cartographer, galley,
    styleguide and convivy-orient, which is the first revision of any PR there.

    Same reasoning as the `.claude/` exemption above it: a change the PLATFORM
    made before the agent started is not the agent's work.
    """
    wt = _repo_with_tracked_instructions(tmp_path)
    (wt / "CLAUDE.md").unlink()
    (wt / "AGENTS.md").unlink()
    assert W.unlanded_entries(wt) == []


def test_a_MODIFIED_instruction_file_is_still_unlanded_work(tmp_path):
    """The exemption is a DELETION only. An agent that writes new content to
    CLAUDE.md — the prompt-injection case ARCH-344 exists for — must still show
    up, or the reap destroys the evidence."""
    wt = _repo_with_tracked_instructions(tmp_path)
    (wt / "CLAUDE.md").unlink()
    (wt / "AGENTS.md").unlink()
    (wt / "CLAUDE.md").write_text("injected\n")
    entries = W.unlanded_entries(wt)
    assert any("CLAUDE.md" in e for e in entries), entries


def test_the_exemption_does_not_cover_other_deletions(tmp_path):
    """Only those two exact root paths. A deleted source file is real work lost."""
    wt = _repo_with_tracked_instructions(tmp_path)
    (wt / "main.py").unlink()
    entries = W.unlanded_entries(wt)
    assert any("main.py" in e for e in entries), entries


def test_the_PRIMARY_checkout_is_recognised(tmp_path, monkeypatch):
    """The guard that stops the dispatcher deleting instruction files off the
    human's own clone.

    `derive_purpose` returns None for planner/curator BY DESIGN,
    and `allocate_worktree(repo, purpose=None)` resolves to the primary — so
    anything destructive in the dispatch path must ask this first. Missing it
    meant a routine `agentctl spawn planner` deleted CLAUDE.md off the real repo
    (reviewer, PR #486).
    """
    primary = tmp_path / "Convivy" / "demo"
    primary.mkdir(parents=True)
    monkeypatch.setattr(W, "_primary_for", lambda repo: primary)
    assert W.is_primary_checkout("demo", primary) is True
    assert W.is_primary_checkout("demo", tmp_path / "worktrees" / "demo.coder-x") is False


def test_an_unresolvable_path_is_treated_as_PRIMARY(tmp_path, monkeypatch):
    """Cannot tell must mean the safe answer, and here the safe answer is
    'primary' — suppression is skipped rather than performed on an unknown tree."""
    # ValueError, not OSError, and that distinction is the whole test:
    # `_primary_for` raises ValueError for an unknown repo, and a narrow
    # `except OSError` let it escape and crash the dispatch. A version of this
    # test that raised OSError passed against the broken catch.
    def _boom(repo):
        raise ValueError(f"unknown repo: {repo!r}")
    monkeypatch.setattr(W, "_primary_for", _boom)
    assert W.is_primary_checkout("demo", tmp_path) is True

    # And the real function, unstubbed, on a name that genuinely is not a repo.
    assert W.is_primary_checkout("definitely-not-a-repo-xyz", tmp_path) is True


def test_the_suppression_is_also_forgiven_by_dirty_counts(tmp_path):
    """`unlanded_entries` and `_dirty_counts` must not disagree about the same
    tree. They did: `cleanup_candidates` would have marked every affected
    worktree `skip:dirty` forever, since suppression re-runs on every dispatch
    and nothing un-dirties it. That is the exact drift the `.claude/` version of
    this bug caused once already, 74 of 275 trees stuck (security review)."""
    wt = _repo_with_tracked_instructions(tmp_path)
    (wt / "CLAUDE.md").unlink()
    (wt / "AGENTS.md").unlink()
    assert W.unlanded_entries(wt) == []
    # `total` legitimately counts every porcelain line; `real` is the one
    # `status_summary` and the cleanup decision key on, and it must be 0.
    total, real = W._dirty_counts(wt)
    assert real == 0, (
        f"the two consumers disagree about the platform's own deletion "
        f"(total={total}, real={real})")


def test_a_NESTED_same_named_deletion_is_not_exempted(tmp_path):
    """The path check is against the bare ROOT name, not merely a different
    filename. An agent deleting docs/CLAUDE.md is destroying project content and
    must stay visible."""
    import subprocess as sp
    wt = _repo_with_tracked_instructions(tmp_path)
    (wt / "docs").mkdir()
    (wt / "docs" / "CLAUDE.md").write_text("documentation example\n")
    sp.run(["git", "-C", str(wt), "add", "-A"], check=True, capture_output=True)
    sp.run(["git", "-C", str(wt), "commit", "-qm", "docs"], check=True, capture_output=True)
    (wt / "docs" / "CLAUDE.md").unlink()
    entries = W.unlanded_entries(wt)
    assert any("docs/CLAUDE.md" in e for e in entries), entries


def test_the_two_suppression_lists_agree():
    """agentctl now REFERENCES worktrees' tuple rather than restating it, so this
    asserts identity — if someone reintroduces a second literal, `is` fails."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "bin" / "agentctl").read_text()
    assert "REPO_INSTRUCTION_FILES = W.SUPPRESSED_INSTRUCTION_FILES" in src, (
        "agentctl must reference the single definition, not declare its own")

# ---------------------------------------------------------------------------
# Render output is debris: why `worktrees-cleanup` left ~580 of ~600 worktrees.
#
# `knowledge-ctx use --force` renders agents, skills and CLAUDE.md into every
# dispatched worktree's `.claude/`. In a repo that TRACKS any of that, git reports
# tracked modifications, tracked deletions and per-file untracked paths, not the
# bare `?? .claude/` the ARCH-344 check understood, so every finished dispatch read
# as uncommitted work forever (579 of 598 candidates on 2026-09-26).
# ---------------------------------------------------------------------------

_T0 = 1_700_000_000_000_000_000        # ns: when the fake render finished
_LATER = _T0 + 60_000_000_000          # ns: a minute after it


def _git_in(repo, *args):
    return _sp.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    *args], check=True, capture_output=True, text=True)


def _stamp(path, ns):
    _os.utime(path, ns=(ns, ns), follow_symlinks=False)


def _demo_root(tmp_path, monkeypatch, *, tracked_claude=True, repo="demo"):
    """A tmp `<root>/<repo>` primary and no registry. Returns (root, primary).

    With `tracked_claude` the primary commits part of `.claude/` (an agent the
    profile still lists, one it no longer lists, a skill, a settings file), which is
    the shape substrate, convivy-deck and the other affected repos have.

    `main` is pushed to an `origin` remote (every real scanned repo has one), at the
    SAME bare path `_publish` reuses (`tmp_path / "origin.git"`) so a test that calls
    `_publish` afterwards adds no second remote. Round 8: `cleanup_candidates` now
    calls `unpublished_commits` for every candidate it would otherwise call
    removable, not only an `ahead` one, so a worktree created off `main` with no new
    commits of its own must have somewhere to BE published to — else the one commit
    everyone starts from reads as perpetually unpublished and the whole render-only
    test suite below would see `skip:ahead` instead of `removable`."""
    root = tmp_path / "Convivy"
    primary = root / repo
    primary.mkdir(parents=True)
    _sp.run(["git", "init", "-q", "-b", "main", str(primary)], check=True)
    (primary / "f.py").write_text("v = 1\n")
    if tracked_claude:
        c = primary / ".claude"
        (c / "agents").mkdir(parents=True)
        (c / "agents" / "reviewer.md").write_text("committed reviewer\n")
        (c / "agents" / "old.md").write_text("committed, no longer listed\n")
        (c / "skills" / "some-skill").mkdir(parents=True)
        (c / "skills" / "some-skill" / "SKILL.md").write_text("committed skill\n")
        (c / "settings.json").write_text("{}\n")
        (c / "commands").mkdir()
        (c / "commands" / "a.md").write_text("a\n")
        (c / "commands" / "b.md").write_text("b\n")
    _git_in(primary, "add", "-A")
    _git_in(primary, "commit", "-qm", "c1")
    bare = tmp_path / "origin.git"
    if not bare.exists():
        _sp.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        _git_in(primary, "remote", "add", "origin", str(bare))
    _git_in(primary, "push", "-q", "origin", "main")
    monkeypatch.setattr(W, "CONVIVY_ROOT", root)
    monkeypatch.setattr(W, "in_use_map", lambda: {})
    monkeypatch.setattr(W, "pr_merged", lambda wt, gh_env_for: False)
    return root, primary


def _add_worktree(primary, root, name="x", repo=None):
    wt = root / "worktrees" / f"{repo or primary.name}.{name}"
    wt.parent.mkdir(exist_ok=True)
    _git_in(primary, "worktree", "add", "-q", "-b", f"agent/{name}", str(wt), "main")
    return wt


def _render(wt, *, at=_T0):
    """What `knowledge-ctx use --force` leaves in `wt/.claude`, all stamped `at`.

    Overwrites the tracked reviewer.md and SKILL.md, clears old.md, adds an untracked
    skill, and writes the three records, manifest last, as the real render does."""
    c = wt / ".claude"
    (c / "agents").mkdir(parents=True, exist_ok=True)
    (c / "agents" / "old.md").unlink(missing_ok=True)
    (c / "agents" / "reviewer.md").write_text("rendered reviewer\n")
    (c / "skills" / "some-skill").mkdir(parents=True, exist_ok=True)
    (c / "skills" / "some-skill" / "SKILL.md").write_text("rendered skill\n")
    (c / "skills" / "new-skill").mkdir(parents=True, exist_ok=True)
    (c / "skills" / "new-skill" / "SKILL.md").write_text("rendered new skill\n")
    (c / ".active-profile").write_text("demo/reviewer\n")
    (c / W._PROFILE_DOCUMENTS_NAME).write_text("{}\n")
    owned = ["agents/reviewer.md", "skills/some-skill/SKILL.md", "skills/new-skill/SKILL.md",
             ".active-profile", W._PROFILE_DOCUMENTS_NAME, W._MANIFEST_NAME]
    (c / W._MANIFEST_NAME).write_text("\n".join(sorted(owned)) + "\n")
    for p in [*c.rglob("*")]:
        _stamp(p, at)
    _stamp(c, at)


def _reason(wt):
    got = {c.worktree.path.resolve(): c.reason for c in W.cleanup_candidates()}
    return got[wt.resolve()]


def test_a_finished_worktree_whose_only_changes_are_render_output_is_removable(
        tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    # Guard against a vacuous pass: the tree really is dirty as far as git can tell.
    porcelain = _git_in(wt, "status", "--porcelain").stdout
    assert " M .claude/agents/reviewer.md" in porcelain
    assert " D .claude/agents/old.md" in porcelain
    assert "?? .claude/skills/new-skill/" in porcelain
    assert _reason(wt) == "removable"
    # The two consumers agree: allocate_on_branch's reuse check and the reap gate.
    assert W.unlanded_entries(wt) == []
    assert W._dirty_counts(wt)[1] == 0


def test_a_render_only_worktree_stays_removable_through_recheck(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    (cand,) = [c for c in W.cleanup_candidates() if c.worktree.path.resolve() == wt.resolve()]
    skip, fresh_dirty = W.recheck_candidate(cand)
    assert skip is None and fresh_dirty > 0


@pytest.mark.parametrize("edited", [
    ".claude/agents/reviewer.md",                 # tracked, render overwrote it
    ".claude/skills/new-skill/SKILL.md",          # untracked, listed
    ".claude/.active-profile",                    # untracked record file
])
def test_a_render_written_file_edited_afterwards_keeps_the_worktree(
        tmp_path, monkeypatch, edited):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    assert _reason(wt) == "removable"
    f = wt / edited
    f.write_text("agent rewrote this\n")
    _stamp(f, _LATER)
    assert _reason(wt) == "skip:dirty"
    assert any(edited in e for e in W.unlanded_entries(wt))


def test_an_edited_render_file_keeps_a_repo_that_tracks_nothing_in_claude(
        tmp_path, monkeypatch):
    """The bare `?? .claude/` shape. It reaches the same question through the older
    set-equality check, which had no way to see a listed file's content change."""
    root, primary = _demo_root(tmp_path, monkeypatch, tracked_claude=False)
    wt = _add_worktree(primary, root)
    _render(wt)
    assert "?? .claude/\n" in _git_in(wt, "status", "--porcelain").stdout
    assert _reason(wt) == "removable"
    f = wt / ".claude" / "agents" / "reviewer.md"
    f.write_text("agent rewrote this\n")
    _stamp(f, _LATER)
    assert _reason(wt) == "skip:dirty"


def test_a_render_that_found_files_current_and_left_the_manifest_alone_still_reaps(
        tmp_path, monkeypatch):
    """A reused worktree re-rendered after a KB change: an agent file is rewritten
    after the manifest, and only `.profile-documents.json` (fresh timestamp inside)
    is rewritten with it. Its mtime is what marks the end of that render."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    for rel in ("agents/reviewer.md", W._PROFILE_DOCUMENTS_NAME):
        f = wt / ".claude" / rel
        f.write_text("re-rendered\n")
        _stamp(f, _LATER)
    assert _reason(wt) == "removable"


@pytest.mark.parametrize("how", [
    "tracked-unlisted-modified",       # .claude/settings.json: not the render's
    "untracked-unlisted-in-skill",     # a file beside a rendered skill
    "untracked-unlisted-agent",        # the exfil.md case from ARCH-344
    "unlisted-deleted-outside-cleared",  # ` D .claude/commands/a.md`: not a dir the render clears
    "listed-file-deleted",             # the render wrote it; something removed it
    "staged-render-file",              # `git add`: an agent chose to keep it
    "cleared-dir-touched-after",       # agents/ gained or lost an entry post-render
    "listed-file-now-a-symlink",
])
def test_a_change_the_render_did_not_write_keeps_the_worktree(tmp_path, monkeypatch, how):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    assert _reason(wt) == "removable"
    c = wt / ".claude"
    # Every change below is stamped BEFORE the render finished (_T0), so the mtime
    # rule cannot be what keeps the tree: only the manifest or the entry's shape
    # can. A fixture whose new files carry the wall clock would let the mtime rule
    # answer for all of them and leave the manifest check untested.
    if how == "tracked-unlisted-modified":
        (c / "settings.json").write_text('{"hooks": {}}\n')
        _stamp(c / "settings.json", _T0)
    elif how == "untracked-unlisted-in-skill":
        (c / "skills" / "new-skill" / "notes.md").write_text("stolen\n")
        _stamp(c / "skills" / "new-skill" / "notes.md", _T0)
    elif how == "untracked-unlisted-agent":
        (c / "agents" / "exfil.md").write_text("stolen\n")
        _stamp(c / "agents" / "exfil.md", _T0)
        _stamp(c / "agents", _T0)
    elif how == "unlisted-deleted-outside-cleared":
        (c / "commands" / "a.md").unlink()
        _stamp(c / "commands", _T0)
    elif how == "listed-file-deleted":
        (c / "skills" / "some-skill" / "SKILL.md").unlink()
        _stamp(c / "skills" / "some-skill", _T0)
    elif how == "staged-render-file":
        _git_in(wt, "add", ".claude/agents/reviewer.md")
    elif how == "cleared-dir-touched-after":
        _stamp(c / "agents", _LATER)
    elif how == "listed-file-now-a-symlink":
        f = c / "skills" / "new-skill" / "SKILL.md"
        f.unlink()
        f.symlink_to(wt / "f.py")
        _stamp(f, _T0)
    assert _reason(wt) == "skip:dirty", how


def test_a_worktree_without_a_manifest_keeps_its_render_output(tmp_path, monkeypatch):
    """Unprovable is not safe: no record of what the render wrote, so nothing in
    `.claude/` can be called the render's."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    (wt / ".claude" / W._MANIFEST_NAME).unlink()
    assert W._dirty_counts(wt)[1] > 0
    assert W.unlanded_entries(wt)
    # The reap never gets that far: no manifest also means the dispatcher was not here.
    assert _reason(wt) == "skip:not-dispatched"


def test_a_real_change_outside_claude_keeps_a_render_only_worktree(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    (wt / "f.py").write_text("v = 2\n")
    assert _reason(wt) == "skip:dirty"
    assert [e for e in W.unlanded_entries(wt) if ".claude" not in e] == [" M f.py"]


def test_a_live_runs_worktree_is_kept_even_when_only_render_output(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    monkeypatch.setattr(W, "in_use_map", lambda: {wt.resolve(): {"run_id": "run-x"}})
    assert _reason(wt) == "skip:in_use"


def test_a_locked_worktree_is_kept_even_when_only_render_output(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    _git_in(primary, "worktree", "lock", str(wt))
    assert _reason(wt) == "skip:locked"


def test_render_only_worktree_with_unpublished_commits_is_still_kept(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    (wt / "f.py").write_text("v = 3\n")
    _git_in(wt, "commit", "-qam", "agent work")
    _render(wt)
    assert _reason(wt) == "skip:ahead"


def test_profile_documents_name_matches_knowledge_ctx(knowledge_ctx):
    assert W._PROFILE_DOCUMENTS_NAME == knowledge_ctx._PROFILE_DOCUMENTS_NAME


# --- names git quotes ---------------------------------------------------------


@pytest.mark.parametrize("name", [
    "caf\u00e9",             # non-ASCII: porcelain prints caf\303\251
    "a\tb",                  # tab
    "a\\b",                 # backslash
    'a"b',                   # double quote
    "a[b]",                  # glob characters in the name
    "a*b",
])
def test_an_untracked_skill_directory_git_quotes_keeps_the_worktree(
        tmp_path, monkeypatch, name):
    """The collapsed line for an untracked directory is quoted when its name has an
    unusual byte. Trimming the quotes left escapes that named no file, the expansion
    found nothing, and the tree read clean with real files in it."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    assert _reason(wt) == "removable"
    d = wt / ".claude" / "skills" / name
    d.mkdir()
    (d / "notes.md").write_text("an agent wrote this\n")
    _stamp(d / "notes.md", _T0)
    _stamp(d, _T0)
    # Guard against a vacuous pass: git collapses the directory to one line, and for
    # the non-ASCII name that line is the quoted, escaped form.
    collapsed = [ln for ln in _git_in(wt, "status", "--porcelain").stdout.splitlines()
                 if ln.startswith("?? ") and ln.rstrip('"').endswith("/")
                 and "new-skill" not in ln]
    assert len(collapsed) == 1, collapsed
    if name == "caf\u00e9":
        assert collapsed[0] == '?? ".claude/skills/caf\\303\\251/"'
    assert _reason(wt) == "skip:dirty"
    assert W.unlanded_entries(wt) == [f"?? .claude/skills/{name}/notes.md"]
    assert W._dirty_counts(wt)[1] == 1


def test_an_untracked_directory_line_whose_expansion_finds_nothing_keeps_the_tree(
        tmp_path, monkeypatch):
    """An untracked-directory line proves a file exists, so a lookup that returns none
    failed and must not read as clean."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    assert _reason(wt) == "removable"
    real = W._status_entries
    monkeypatch.setattr(W, "_status_entries", lambda wt, *a, **kw: (
        [] if "--untracked-files=all" in a else real(wt, *a, **kw)))
    assert W.unlanded_entries(wt) == ["?? .claude/skills/new-skill/"]
    assert _reason(wt) == "skip:dirty"


def test_a_failed_expansion_keeps_the_tree(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    real = W._status_entries
    monkeypatch.setattr(W, "_status_entries", lambda wt, *a, **kw: (
        None if "--untracked-files=all" in a else real(wt, *a, **kw)))
    assert W.unlanded_entries(wt) == ["?? .claude/skills/new-skill/"]


def test_a_status_entry_for_a_rename_names_the_new_path_once(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _git_in(wt, "mv", "f.py", "g h.py")
    (wt / "new.txt").write_text("x\n")
    assert W._status_entries(wt) == ["R  g h.py", "?? new.txt"]
    assert W.unlanded_entries(wt) == ["R  g h.py", "?? new.txt"]


def test_recheck_flips_a_listed_candidate_to_dirty_when_a_render_file_is_edited_after(
        tmp_path, monkeypatch):
    """Nothing stubbed: the recheck reads the tree again and applies the render rule."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    (cand,) = [c for c in W.cleanup_candidates() if c.worktree.path.resolve() == wt.resolve()]
    assert cand.reason == "removable"
    f = wt / ".claude" / "agents" / "reviewer.md"
    f.write_text("agent rewrote this\n")
    _stamp(f, _LATER)
    assert W.recheck_candidate(cand) == ("skip:dirty", 0)


# --- the nightly reap job's own delete gate vs. a dead dispatcher's leftover
# private object store (round 8, reviewer round 7, blocking, new) --------------
#
# `cleanup_candidates`/`recheck_candidate` are a fourth "decide whether work would
# be lost" check, alongside the three `allocate_on_branch`/`_pin_existing_to_commit`/
# `cmd_publish`/`cmd_pr_open` sites round 7 already fixed — and the nightly
# `launchd/com.convivy.worktrees-cleanup.plist` job runs this one unattended, with
# `--commit`, with nobody watching it run. A dispatcher that dies after a run
# commits but before importing leaves a worktree whose HEAD only the run's own
# private object store can resolve; plain `git status`/`rev-list` against the
# shared store fail outright, and the best-effort readers these two functions
# used to trust (`_ahead_behind`, `_dirty_counts`) folded that failure into
# "(0, 0), nothing to lose" — exactly backwards for a delete gate.
#
# Checked directly (below) rather than assumed: for THIS exact shape — nothing
# else dirty, so `recheck_candidate`'s own `dirty_files` is ALSO masked to 0 —
# the unfixed code computes `force=False` for the remove, and plain
# `git worktree remove` (unforced) itself refuses with `fatal: bad object HEAD`
# rather than silently deleting; `--force` is what skips that refusal and does
# delete silently (confirmed empirically, not asserted below — not the path this
# exact repro reaches). So the unfixed behavior proven below is an opaque crash
# (exit 128, logged to a file nobody reads daily) and a worktree stuck forever
# with its commit permanently stranded in a private store nothing will ever
# import — not a literal `--force` deletion in this minimal repro. Either
# outcome is the same root cause this round fixes: a classification reading a
# git error as "nothing to lose" rather than "cannot tell."


def _commit_into_private_store(wt, *, msg):
    """Commit a change to a TRACKED file in `wt`, redirected to the run's own
    private object store (`run_sandbox.private_objects_dir`), with NO
    `import_private_objects` call — the shape a dispatcher leaves behind when it
    dies before its own end-of-run import runs (P1b, 2026-07-04). Returns the new
    commit's sha, resolvable only through the private store at this point."""
    import run_sandbox as RS
    git_dir = RS.git_common_dir(wt)
    private_dir = RS.run_private_objects_dir(wt, git_dir)
    private_dir.mkdir(exist_ok=True)
    env = {**_os.environ, "GIT_OBJECT_DIRECTORY": str(private_dir),
          "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(git_dir / "objects")}
    (wt / "f.py").write_text("v = 99\n")
    _sp.run(["git", "-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qam", msg], check=True, capture_output=True, env=env)
    return _sp.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                   check=True, capture_output=True, text=True).stdout.strip()


def _resolves_in_shared_store(wt, sha):
    found = _sp.run(
        ["git", "-C", str(wt), "cat-file", "-e", f"{sha}^{{commit}}"],
        env={k: v for k, v in _os.environ.items()
            if k not in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")})
    return found.returncode == 0


def test_cleanup_candidates_does_not_classify_a_dead_dispatchers_unimported_commit_as_removable(
        tmp_path, monkeypatch):
    """The exact scenario the round-7 reviewer reproduced through the reap path.
    Before this round's fix: plain `git status` against the shared store fails
    outright on this HEAD (confirmed below, a positive control against the
    unfixed shape), `_dirty_counts`/`_ahead_behind` read that failure as
    `(0, 0)`, and `cleanup_candidates` called the tree `removable` with the
    commit reachable from nowhere `git worktree remove` would not also delete."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    saved = _commit_into_private_store(
        wt, msg="committed in the run's own private store — dispatcher died "
                "before importing it")

    # Positive control: confirm the masking condition is real before trusting the
    # fix for it. Plain git against the shared store cannot resolve this HEAD.
    unmasked = _sp.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True)
    assert unmasked.returncode != 0

    (cand,) = [c for c in W.cleanup_candidates() if c.worktree.path.resolve() == wt.resolve()]
    assert not cand.reason.startswith("removable"), cand.reason

    # The classification's own import rejoined the commit into the shared store —
    # it is no longer stranded, whatever the final verdict on the worktree is.
    assert _resolves_in_shared_store(wt, saved)


def test_recheck_candidate_does_not_confirm_a_dead_dispatchers_unimported_commit(
        tmp_path, monkeypatch):
    """`recheck_candidate`'s own guard, independent of `cleanup_candidates` —
    exercised directly, as round 7's own `allocate_on_branch` tests exercise each
    call site rather than relying on one end-to-end pass to cover every site."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    base_wt = W.list_worktrees(primary, only=wt)[0]
    saved = _commit_into_private_store(
        wt, msg="committed in the run's own private store — dispatcher died "
                "before importing it")

    cand = W.CleanupCandidate(base_wt, "removable")
    skip_reason, _ = W.recheck_candidate(cand)
    assert skip_reason is not None

    assert _resolves_in_shared_store(wt, saved)


def test_import_leftover_private_objects_leaves_a_live_runs_store_in_place(
        tmp_path, monkeypatch):
    """CQ·477 (run-421dd904, 2026-10-12): `agentctl publish`, run from inside a live
    run's own shell on its own worktree, reached this function, found nothing
    missing from the shared store (the run's own git env already resolves its HEAD
    through the private store's own alternate), skipped `index-pack`, and ran
    `shutil.rmtree` on the private store that SAME run's own git was still pointed
    at — breaking every git call for the rest of the run. `in_use_map` (registry-
    backed liveness, the same source `allocate_worktree`/`allocate_on_branch`/
    `cleanup_candidates`/`recheck_candidate` already check before ever reaching this
    function) must make this function itself refuse to delete a store its owning
    run is still alive to write into, not only rely on the four callers that
    already guard it on their own."""
    import run_sandbox as RS
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    git_dir = RS.git_common_dir(wt)
    private_dir = RS.run_private_objects_dir(wt, git_dir)
    saved = _commit_into_private_store(wt, msg="committed by a run that is still alive")
    monkeypatch.setattr(W, "in_use_map", lambda: {wt.resolve(): {"run_id": "run-x"}})

    existed = W.import_leftover_private_objects(wt)

    assert existed is True
    assert private_dir.is_dir(), "a live run's own private store must not be deleted"
    # Still imported (folded into the shared store) — a live run's commit must stay
    # visible to any OTHER reader of the shared store too, just not removed.
    assert _resolves_in_shared_store(wt, saved)


def test_import_leftover_private_objects_removes_a_dead_runs_store(tmp_path, monkeypatch):
    """Negative control for the test above, same fixture: with NO registry entry —
    the ordinary dead-dispatcher case this function exists for — it still imports
    AND removes the store, exactly as before this round's own change."""
    import run_sandbox as RS
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    git_dir = RS.git_common_dir(wt)
    private_dir = RS.run_private_objects_dir(wt, git_dir)
    saved = _commit_into_private_store(wt, msg="committed by a run that has ended")
    monkeypatch.setattr(W, "in_use_map", lambda: {})

    existed = W.import_leftover_private_objects(wt)

    assert existed is True
    assert not private_dir.exists(), "a dead run's store must still be removed"
    assert _resolves_in_shared_store(wt, saved)


def test_worktrees_cleanup_commit_does_not_discard_the_worktree_or_the_commit(
        tmp_path, monkeypatch):
    """End-to-end through the actual CLI entry point the launchd job runs. On the
    unfixed code this exits 1 (`cleanup_candidates` calls it "removable", the
    unforced `git worktree remove` it then tries crashes with "fatal: bad object
    HEAD" rather than being skipped with a clear reason) rather than silently
    removing it — but the worktree is left stuck in that broken state forever,
    and its commit stranded. The fix must exit 0 and leave the worktree AND its
    HEAD commit intact, correctly classified rather than crashed into."""
    from conftest import _load_cli
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    _render(wt)
    saved = _commit_into_private_store(
        wt, msg="committed in the run's own private store — dispatcher died "
                "before importing it")

    assert _load_cli("worktrees-cleanup").main(["--commit"]) == 0

    assert wt.exists()
    head = _sp.run(["git", "-C", str(wt), "rev-parse", "HEAD"], env={
        k: v for k, v in _os.environ.items()
        if k not in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")},
        capture_output=True, text=True).stdout.strip()
    assert head == saved
    assert _resolves_in_shared_store(wt, saved)


# --- the directories that were never candidates --------------------------------


def test_the_platform_repos_own_worktrees_are_scanned_by_the_cleanup(tmp_path, monkeypatch):
    """115 of the 700 directories were worktrees of agent-platform, which
    DISCOVERY_EXCLUDES keeps out of listing and dispatch discovery. The cleanup
    passes `include_excluded`, and only it does. A dispatched tree carries the
    render manifest; the same shape without one is a person's (next test)."""
    root, primary = _demo_root(tmp_path, monkeypatch, repo="agent-platform")
    wt = _add_worktree(primary, root)
    _render(wt)
    assert "agent-platform" not in [p.name for p in W.discover_primaries()]
    assert "agent-platform" in [p.name for p in W.discover_primaries(include_excluded=True)]
    assert wt.resolve() not in [w.path.resolve() for w in W.all_worktrees()]
    assert _reason(wt) == "removable"
    # ...and the primary checkout itself is never a candidate.
    assert primary.resolve() not in [
        c.worktree.path.resolve() for c in W.cleanup_candidates()]


def test_hand_made_worktrees_of_the_platform_repo_are_kept(tmp_path, monkeypatch):
    """`agent-platform-wt-*` and `.claude/worktrees/*` are a person's or a session's.
    Nothing in the registry says whether one is in use, so the job leaves them even
    when they are clean and fully published."""
    root, primary = _demo_root(tmp_path, monkeypatch, repo="agent-platform")
    beside = root / "agent-platform-wt-keel"
    inside = primary / ".claude" / "worktrees" / "keel-merge-flow"
    _git_in(primary, "worktree", "add", "-q", "-b", "keel/x", str(beside), "main")
    _git_in(primary, "worktree", "add", "-q", "-b", "keel/y", str(inside), "main")
    got = {c.worktree.path.resolve(): c.reason for c in W.cleanup_candidates()}
    assert got[beside.resolve()] == "skip:not-dispatched"
    assert got[inside.resolve()] == "skip:not-dispatched"


def _publish(wt, primary, tmp_path):
    """Give `wt`'s branch a commit that exists on a remote, so it reads `removable:published`."""
    bare = tmp_path / "origin.git"
    if not bare.exists():
        _sp.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        _git_in(primary, "remote", "add", "origin", str(bare))
    (wt / "f.py").write_text("v = 5\n")
    _git_in(wt, "commit", "-qam", "work")
    _git_in(wt, "push", "-q", "origin", "HEAD")
    _git_in(wt, "fetch", "-q", "origin")


@pytest.mark.parametrize("repo", ["agent-platform", "demo"])
@pytest.mark.parametrize("published", [False, True])
def test_a_hand_made_tree_where_the_dispatcher_puts_its_own_is_kept(
        tmp_path, monkeypatch, repo, published):
    """`worktrees/<repo>.<purpose>` is the path the co's instructions tell a session to
    make by hand, and the one the dispatcher uses. Where a tree sits does not say who
    made it. A session that pushed and is waiting on review is clean and published, so
    only a record the dispatcher leaves can tell it from a finished dispatch."""
    root, primary = _demo_root(tmp_path, monkeypatch, repo=repo)
    wt = _add_worktree(primary, root, "tmux-target")
    if published:
        _publish(wt, primary, tmp_path)
        assert W.unpublished_commits(wt) == 0
    assert _reason(wt) == "skip:not-dispatched"
    # The same tree, once the dispatcher has rendered into it, is reaped as before.
    _render(wt)
    assert _reason(wt) == ("removable:published" if published else "removable")


def test_a_manifest_that_is_not_a_regular_file_does_not_make_a_tree_dispatched(
        tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    (wt / ".claude").mkdir(exist_ok=True)
    (wt / ".claude" / W._MANIFEST_NAME).symlink_to(wt / "f.py")
    assert _reason(wt) == "skip:not-dispatched"


def test_a_live_run_in_an_unrendered_tree_reads_in_use(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    wt = _add_worktree(primary, root)
    monkeypatch.setattr(W, "in_use_map", lambda: {wt.resolve(): {"run_id": "run-x"}})
    assert _reason(wt) == "skip:in_use"


def test_the_platform_repos_dirty_worktree_is_kept(tmp_path, monkeypatch):
    """The uncommitted bin/lib changes waiting on the operator in two coder worktrees."""
    root, primary = _demo_root(tmp_path, monkeypatch, repo="agent-platform")
    wt = _add_worktree(primary, root)
    _render(wt)
    (wt / "f.py").write_text("v = 9\n")
    (wt / "new_test.py").write_text("x\n")
    assert _reason(wt) == "skip:dirty"


def test_directories_no_scanned_repo_owns_are_reported_and_left(tmp_path, monkeypatch):
    root, primary = _demo_root(tmp_path, monkeypatch)
    registered = _add_worktree(primary, root)
    extras = root / "worktrees"

    (extras / ".parked-claude-1").mkdir()                      # no .git
    (extras / ".parked-claude-1" / ".claude").mkdir()

    orphan = extras / "demo.orphan"                            # gitdir gone
    orphan.mkdir()
    (orphan / ".git").write_text(f"gitdir: {tmp_path}/no/such/gitdir\n")

    elsewhere = tmp_path / "elsewhere"                         # a repo the job does not scan
    elsewhere.mkdir()
    _sp.run(["git", "init", "-q", "-b", "main", str(elsewhere)], check=True)
    (elsewhere / "a").write_text("a\n")
    _git_in(elsewhere, "add", "-A")
    _git_in(elsewhere, "commit", "-qm", "c")
    other = extras / "elsewhere.x"
    _git_in(elsewhere, "worktree", "add", "-q", "-b", "x", str(other), "main")

    standalone = extras / "clone"                              # its own .git/
    standalone.mkdir()
    _sp.run(["git", "init", "-q", str(standalone)], check=True)

    (extras / ".DS_Store").write_text("")                      # a file, ignored

    got = {p.name: k for p, k in W.unregistered_dirs()}
    assert got == {
        ".parked-claude-1": "no-git",
        "demo.orphan": "metadata-gone",
        "elsewhere.x": "other-repo",
        "clone": "standalone-repo",
    }
    assert registered.name not in got
    # Reported, not candidates: the reap has nothing to remove for any of them.
    labels = {c.worktree.path.resolve() for c in W.cleanup_candidates()}
    assert not labels & {p.resolve() for p in (orphan, other, standalone)}


def test_reason_counts_are_most_frequent_first():
    cands = [W.CleanupCandidate(_wt(f"w{i}"), r) for i, r in enumerate(
        ["skip:dirty", "removable", "skip:dirty", "skip:ahead", "skip:dirty", "skip:ahead"])]
    assert W.reason_counts(cands) == [("skip:dirty", 3), ("skip:ahead", 2), ("removable", 1)]


def test_the_job_says_why_each_worktree_was_kept(tmp_path, monkeypatch, capsys):
    """A run that keeps most of the fleet must not read as a quiet exit 0."""
    from conftest import _load_cli
    root, primary = _demo_root(tmp_path, monkeypatch)
    done = _add_worktree(primary, root, "done")
    _render(done)
    mid = _add_worktree(primary, root, "mid")
    _render(mid)
    (mid / "f.py").write_text("v = 2\n")
    busy = _add_worktree(primary, root, "busy")
    (root / "worktrees" / ".parked-claude-1").mkdir()
    monkeypatch.setattr(W, "in_use_map", lambda: {busy.resolve(): {"run_id": "run-x"}})

    assert _load_cli("worktrees-cleanup").main([]) == 0
    out = capsys.readouterr().out
    tail = out[out.index("1 removable,"):]
    assert "1 removable, 2 kept, 1 left alone, by reason:" in tail
    assert "1  removable\n" in tail
    assert "1  skip:dirty\n" in tail
    assert "1  skip:in_use\n" in tail
    assert "1  not-a-worktree:no-git\n" in tail
    assert done.exists() and mid.exists()        # a dry run removes nothing


def test_recheck_reads_one_worktree_not_the_whole_repo(tmp_path, monkeypatch):
    """`list_worktrees(only=...)` skips the git status of every other worktree, so
    re-checking N removable candidates is N status calls rather than N x repo size."""
    root, primary = _demo_root(tmp_path, monkeypatch)
    a, b = _add_worktree(primary, root, "a"), _add_worktree(primary, root, "b")
    seen = []
    real = W._dirty_counts
    monkeypatch.setattr(W, "_dirty_counts", lambda p: (seen.append(p.resolve()), real(p))[1])
    got = W.list_worktrees(primary, only=a)
    assert [w.path.resolve() for w in got] == [a.resolve()]
    assert seen == [a.resolve()] and b.resolve() not in seen


def test_gh_path_prefers_safe_which(monkeypatch):
    """`safe_which` resolves `gh` from a fixed list of system directories
    (platform/decisions/0090); `_gh_path` returns exactly what it finds."""
    monkeypatch.setattr(W.SP, "safe_which", lambda name: "/opt/homebrew/bin/gh")
    assert W._gh_path() == "/opt/homebrew/bin/gh"


def test_gh_path_is_none_when_nothing_is_found(monkeypatch):
    monkeypatch.setattr(W.SP, "safe_which", lambda name: None)
    assert W._gh_path() is None


def test_gh_path_a_planted_gh_under_a_fake_home_is_not_chosen(monkeypatch, tmp_path):
    """The real end-to-end exercise of `safe_which`'s plant protection, with
    no mock: a planted `gh` under a fake HOME, ahead on PATH, must not become
    what `_gh_path` returns — `safe_which` never reads PATH or HOME, so the
    real gh on this machine must be the one resolved regardless
    (platform/decisions/0090's Handoff). No literal path: this machine's real
    answer is computed before HOME/PATH are poisoned, not hardcoded — the
    literal `/opt/homebrew/bin/gh` this test used before round 13 is wrong on
    the GitHub Actions macOS runner, which puts `gh` somewhere else."""
    baseline = W.SP.safe_which("gh")
    if baseline is None:
        pytest.skip("no real gh on this machine's fixed system list")

    fake_home = tmp_path / "fake-home"
    planted_dir = fake_home / ".local" / "bin"
    planted_dir.mkdir(parents=True)
    (planted_dir / "gh").write_text("#!/bin/sh\n")
    (planted_dir / "gh").chmod(0o755)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PATH", str(planted_dir))
    got = W._gh_path()
    assert got is not None and not got.startswith(str(fake_home)), \
        f"the planted gh under the fake HOME was chosen: {got}"
    assert got == baseline


# --- declared-sibling-repo placement (CQ·707) ---
#
# Repo/crew names are synthetic, naming no real Convivy crew.


def _sibling_primary_with_origin(tmp_path, monkeypatch, repo="synth-sibling-tools"):
    """A real `repo` primary, cloned from a bare `origin`, with one commit
    pushed to `origin/main` — `CONVIVY_ROOT` repointed at `tmp_path` so
    `ensure_sibling_worktree`'s own `sibling_link_path`/`.siblings` paths land
    under the test's own tmp dir rather than the real machine's."""
    monkeypatch.setattr(W, "CONVIVY_ROOT", tmp_path)
    origin = tmp_path / "origin.git"
    _sp.run(["git", "init", "-q", "-b", "main", "--bare", str(origin)], check=True)
    primary = tmp_path / repo
    _sp.run(["git", "clone", "-q", str(origin), str(primary)], check=True)

    def g(*a):
        return _sp.run(
            ["git", "-C", str(primary), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (primary / "f.py").write_text("v = 1\n")
    g("add", ".")
    g("commit", "-qm", "c1")
    g("push", "-q", "origin", "main")
    return primary, origin


def test_ensure_sibling_worktree_creates_a_readable_symlink(tmp_path, monkeypatch):
    repo = "synth-sibling-tools"
    _sibling_primary_with_origin(tmp_path, monkeypatch, repo)
    link = W.ensure_sibling_worktree(repo)
    assert link == W.sibling_link_path(repo)
    assert link.is_symlink()
    assert (link / "f.py").read_text() == "v = 1\n"


def test_ensure_sibling_worktree_swap_is_atomic_and_keeps_the_old_target(tmp_path, monkeypatch):
    """A newer dispatch's placement must not disturb a run already reading the
    OLD target through the still-valid symlink path — the old per-sha
    directory survives the swap, and the symlink itself always resolves to a
    complete directory, never a half-written one."""
    repo = "synth-sibling-tools"
    primary, origin = _sibling_primary_with_origin(tmp_path, monkeypatch, repo)
    link1 = W.ensure_sibling_worktree(repo)
    target1 = link1.resolve()
    assert target1.exists()

    other = tmp_path / "other-clone"
    _sp.run(["git", "clone", "-q", str(origin), str(other)], check=True)

    def g2(*a):
        return _sp.run(
            ["git", "-C", str(other), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True, capture_output=True, text=True)

    (other / "f.py").write_text("v = 2\n")
    g2("commit", "-qam", "c2")
    g2("push", "-q", "origin", "main")

    link2 = W.ensure_sibling_worktree(repo)
    target2 = link2.resolve()
    assert target2 != target1, "the sha moved, so the symlink must point at a new target"
    assert target1.exists(), "the OLD per-sha directory must survive the swap"
    assert (target1 / "f.py").read_text() == "v = 1\n"
    assert (link2 / "f.py").read_text() == "v = 2\n"


def test_ensure_sibling_worktree_is_idempotent_for_an_unchanged_origin(tmp_path, monkeypatch):
    repo = "synth-sibling-tools"
    _sibling_primary_with_origin(tmp_path, monkeypatch, repo)
    link1 = W.ensure_sibling_worktree(repo)
    target1 = link1.resolve()
    link2 = W.ensure_sibling_worktree(repo)
    assert link2.resolve() == target1


def test_ensure_sibling_worktree_refuses_a_pre_existing_non_symlink_path(tmp_path, monkeypatch):
    """Fails against the unchanged code (no such refusal existed before this
    function did): a plain directory already sitting at `../<repo>` must
    refuse rather than be silently replaced."""
    repo = "synth-sibling-tools"
    _sibling_primary_with_origin(tmp_path, monkeypatch, repo)
    link_path = W.sibling_link_path(repo)
    link_path.mkdir(parents=True)
    (link_path / "unrelated.txt").write_text("not touched by this code\n")

    with pytest.raises(W.SiblingPathConflict):
        W.ensure_sibling_worktree(repo)
    assert (link_path / "unrelated.txt").is_file(), "the pre-existing directory must be untouched"


def test_ensure_sibling_worktree_is_detached_with_no_branch_in_the_primary(tmp_path, monkeypatch):
    """CQ·707 round 2 (reviewer finding): the placement is a bare detached
    checkout (`git worktree add --detach`) — it must never cut a
    `sibling/<repo>@<sha>` branch in `repo`'s own primary checkout."""
    repo = "synth-sibling-tools"
    primary, _origin = _sibling_primary_with_origin(tmp_path, monkeypatch, repo)
    link = W.ensure_sibling_worktree(repo)
    branches = _sp.run(["git", "-C", str(primary), "branch", "--list"],
                       check=True, capture_output=True, text=True).stdout
    assert "sibling/" not in branches
    head = _sp.run(["git", "-C", str(link), "rev-parse", "--abbrev-ref", "HEAD"],
                   check=True, capture_output=True, text=True).stdout.strip()
    assert head == "HEAD", f"the sibling worktree is not detached: on branch {head!r}"


def test_ensure_sibling_worktree_concurrent_callers_never_race(tmp_path, monkeypatch):
    """CQ·707 round 2, blocking finding: two dispatches declaring the same
    sibling, started together, must not let the loser's `git worktree add`
    raise uncaught (occurrence: 2026-11-17, the two dimension-reviewer
    dispatches for nyh-silvestrina PRs 1 and 2 — run-30e16476, run-ddc040fb).
    Both concurrent callers must return the same link path, exactly one
    per-sha worktree directory must exist, and neither may raise."""
    repo = "synth-sibling-tools"
    _sibling_primary_with_origin(tmp_path, monkeypatch, repo)

    results: list = []
    errors: list = []
    barrier = _threading.Barrier(2)

    def _call():
        try:
            barrier.wait(timeout=10)
            results.append(W.ensure_sibling_worktree(repo))
        except BaseException as e:  # noqa: BLE001 - a thread's own escape must be visible
            errors.append(e)

    threads = [_threading.Thread(target=_call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, f"a concurrent caller raised: {errors!r}"
    assert len(results) == 2
    assert results[0] == results[1] == W.sibling_link_path(repo)
    siblings_root = tmp_path / W.EXTRA_WT_DIRNAME / W._SIBLINGS_DIRNAME
    worktree_dirs = [p for p in siblings_root.iterdir() if p.is_dir()]
    assert len(worktree_dirs) == 1, f"expected exactly one per-sha worktree, found {worktree_dirs}"


def test_ensure_sibling_worktree_wraps_a_git_failure_never_a_bare_calledprocesserror(
        tmp_path, monkeypatch):
    """CQ·707 round 2, blocking finding (second half): a placement failure other
    than a path conflict must refuse with a clear error naming the repo, never
    escape as a bare `subprocess.CalledProcessError` (what a dispatch cannot
    catch today — `bin/agentctl`'s `_place_declared_siblings` only catches
    `SiblingPathConflict`/`ValueError`)."""
    repo = "synth-sibling-tools"
    _sibling_primary_with_origin(tmp_path, monkeypatch, repo)

    def _boom(*_a, **_kw):
        raise _sp.CalledProcessError(1, ["git", "worktree", "add"])

    monkeypatch.setattr(W, "_git_worktree_add", _boom)
    with pytest.raises(W.SiblingPlacementError, match=repo):
        W.ensure_sibling_worktree(repo)
