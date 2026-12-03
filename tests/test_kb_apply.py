"""`agentctl kb apply` — the sha-gated, policy-gated write path (ARCH-408).

Driven against real git repositories. The property under test is that a write is
evaluated against fresh `origin/main` INSIDE the write lock, and a mock of the
git layer would assume away exactly the race this exists to close.
"""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

import issue_client
import kb_writes as kw

DOC = """---
id: platform/reference/{slug}
kind: reference
project: platform
title: {title}
status: current
audience: [architect]
last_reviewed: 2026-07-25
authors: [operator]
---

{body}
"""


def _git(repo: Path, *a):
    return subprocess.run(["git", "-C", str(repo), *a],
                          capture_output=True, text=True, check=False)


def _write_doc(root: Path, rel: str, *, slug: str, body: str, title: str = "A doc") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DOC.format(slug=slug, title=title, body=body))
    return path


SEEDED = "projects/platform/reference/seeded.md"
ROSTER = "projects/agent-platform/agents/reviewer.md"


def _admit_body(**extra):
    """A `POST /reference/admission` 200 body that admits the write
    (library-protocol.md §4.1). Carries `clauses_waived` (library#306's served
    signal, knowledge#974) as `[]`, since nothing is waived on an ordinary
    admitted write."""
    body = {"may_land": True, "errors": [], "clauses_checked": ["frontmatter", "checkout"],
            "clauses_refused": [], "clauses_waived": []}
    body.update(extra)
    return body


def _default_library_post(path, name, body):
    """`cage`'s default stub for `agentctl._library_post`: admits every
    `/reference/admission` ask, so every test in this module that is not ABOUT
    the admission gate (CQ·531) keeps testing exactly what it tested before
    that gate existed, with no network call and no real credential read. The
    admission tests below override this per-test with their own stub."""
    assert path == "/reference/admission", f"unexpected Library POST in a kb apply test: {path}"
    return 200, _admit_body()


@pytest.fixture(scope="session")
def _cage_template(tmp_path_factory):
    """The `cage` fixture's origin/seed/checkout topology (11 git subprocess
    calls — init, config, add, commit, remote, push, clone, config), built
    once rather than by every one of the 170+ tests that request `cage`.
    `cage` copies these three directories rather than re-deriving them, and
    re-points each copy's `origin` remote at ITS OWN copy of the bare repo,
    since `git clone`/`remote add` bakes the template's own absolute path
    into `.git/config`."""
    root = tmp_path_factory.mktemp("cage-template")
    origin = root / "origin"
    origin.mkdir()
    _git(origin, "init", "--quiet", "--bare", "--initial-branch=main")

    seed = root / "seed"
    seed.mkdir()
    _git(seed, "init", "--quiet", "--initial-branch=main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    # Git's detached auto-maintenance after a commit briefly holds
    # objects/maintenance.lock, which races the `cage` fixture's copytree of
    # this template.
    _git(seed, "config", "maintenance.auto", "false")
    _git(seed, "config", "gc.auto", "0")
    _write_doc(seed, SEEDED, slug="seeded", body="Original body.")
    _write_doc(seed, ROSTER, slug="reviewer", body="Roster doc.")
    _git(seed, "add", "-A")
    _git(seed, "commit", "--quiet", "-m", "seed")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "--quiet", "-u", "origin", "main")

    checkout = root / "knowledge"
    subprocess.run(["git", "clone", "--quiet", str(origin), str(checkout)],
                   capture_output=True, text=True, check=True)
    _git(checkout, "config", "user.email", "t@example.com")
    _git(checkout, "config", "user.name", "T")
    return root


@pytest.fixture
def cage(tmp_path, monkeypatch, agentctl, library_identity, _cage_template):
    """An origin, a shared checkout, and a cage worktree path — the real topology."""
    origin = tmp_path / "origin"
    seed = tmp_path / "seed"
    checkout = tmp_path / "knowledge"
    shutil.copytree(_cage_template / "origin", origin)
    shutil.copytree(_cage_template / "seed", seed)
    shutil.copytree(_cage_template / "knowledge", checkout)
    # The template's own absolute path, baked into `seed`'s and `checkout`'s
    # `.git/config` by `remote add`/`clone` above, re-pointed at THIS test's copy.
    _git(seed, "remote", "set-url", "origin", str(origin))
    _git(checkout, "remote", "set-url", "origin", str(origin))

    monkeypatch.setattr(agentctl, "KNOWLEDGE_ROOT", checkout)
    monkeypatch.setattr(agentctl, "SCRIBE_WORKTREE", tmp_path / "cage-wt")
    # `_kb_resolve_ref` looks up any `args.doc` that does not end in
    # `.md`/`.yaml`/`.yml` (a `.txt` argument, as the non-md refusal test
    # passes) against `agentctl.KB_INDEX` — the real machine's
    # `~/.knowledge-index/index.db` unless repointed here. This cage has no
    # such index of its own, so this must resolve to "missing" rather than
    # reach the real one.
    monkeypatch.setattr(agentctl, "KB_INDEX", tmp_path / "no-knowledge-index.db")
    monkeypatch.setattr(kw, "DB", tmp_path / "kb-writes.db")
    monkeypatch.setattr(agentctl, "_kb_writes", lambda: kw)
    monkeypatch.setattr(agentctl, "_library_post", _default_library_post)
    kw.ensure_db()
    return Namespace(origin=origin, seed=seed, checkout=checkout, tmp=tmp_path)


def _args(doc, base_sha, provenance="in-session", **kw_):
    base = {"doc": doc, "base_sha": base_sha, "provenance": provenance,
            "edits": None, "content": None, "content_file": None, "edits_file": None,
            "message": None, "holder": "run-test",
            "allow_overwrite": False, "dry_run": False, "no_push": False,
            "no_sync": True}
    base.update(kw_)
    return Namespace(**base)


def _sha_on_origin(cage, rel: str) -> str:
    r = _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    assert r.returncode == 0
    out = _git(cage.checkout, "show", f"origin/main:{rel}")
    return kw.content_sha(out.stdout if out.returncode == 0 else "")


def _origin_content(cage, rel: str) -> str:
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    return _git(cage.checkout, "show", f"origin/main:{rel}").stdout


# --- the happy path ----------------------------------------------------------


def test_apply_edits_and_pushes(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited body."}]'))
    assert rc == 0
    assert "Edited body." in _origin_content(cage, SEEDED)


def test_the_commit_carries_the_audit_trailer(cage, agentctl):
    """The git log is the audit surface: any main commit without this trailer and
    without a merge parent is a write that bypassed the cage."""
    sha = _sha_on_origin(cage, SEEDED)
    agentctl.cmd_kb_apply(_args(
        SEEDED, sha, provenance="in-session",
        edits='[{"old": "Original body.", "new": "Edited."}]'))
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    msg = _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout
    assert f"KB-Write: update {SEEDED} in-session run-test" in msg


def _apply_and_read_message(cage, agentctl) -> str:
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited."}]'))
    assert rc == 0
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    return _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout


def test_a_write_with_no_run_carries_no_coauthor_line(cage, agentctl, monkeypatch):
    """An operator's hand save must not credit Claude (knowledge commit f0a79db)."""
    monkeypatch.delenv("AGENTCTL_RUN_ID", raising=False)
    msg = _apply_and_read_message(cage, agentctl)
    assert "Co-Authored-By" not in msg
    assert "KB-Write: update" in msg


def test_a_write_from_a_run_names_the_model_that_ran(cage, agentctl, monkeypatch):
    rd = cage.tmp / "agent-runs" / "2026-09-23" / "run-abcd1234"
    rd.mkdir(parents=True)
    (rd / "meta.json").write_text(json.dumps({"model": "deepseek/deepseek-v4-flash"}))
    monkeypatch.setattr(agentctl, "RUNS_ROOT", cage.tmp / "agent-runs")
    monkeypatch.setenv("AGENTCTL_RUN_ID", "run-abcd1234")
    msg = _apply_and_read_message(cage, agentctl)
    name = agentctl.model_display_name("deepseek/deepseek-v4-flash")
    assert msg.rstrip().endswith(f"Co-Authored-By: {name} <noreply@models.invalid>")
    assert "Opus" not in msg


def test_apply_creates_a_new_doc_from_the_empty_sha(cage, agentctl):
    body = DOC.format(slug="fresh", title="Fresh", body="Brand new.")
    rc = agentctl.cmd_kb_apply(_args(
        "projects/platform/reference/fresh.md", kw.content_sha(""), content=body))
    assert rc == 0
    assert "Brand new." in _origin_content(cage, "projects/platform/reference/fresh.md")


def test_a_document_the_indexer_would_drop_is_refused_and_nothing_reaches_main(
        cage, agentctl, capsys):
    """validate.py only WARNS on an audience value outside the roster, and the
    indexer drops the row. On 2026-09-12 kb_create reported "created" for such a
    decision, it landed on main, and no agent could read it
    (issue_01M2BVA23ZC5EJHXXZN5VZB9VZ). The write must refuse with exit 6, restore
    the cage, and commit nothing."""
    rel = "projects/platform/reference/dropped.md"
    body = DOC.format(slug="dropped", title="Dropped", body="Would vanish.").replace(
        "audience: [architect]", "audience: [architect, not-a-roster-agent]")
    main_before = _git(cage.origin, "rev-parse", "main").stdout.strip()
    rc = agentctl.cmd_kb_apply(_args(rel, kw.content_sha(""), content=body))
    err = capsys.readouterr().err
    assert rc == 6, err
    assert "indexer would drop" in err and "not-a-roster-agent" in err, err
    assert _git(cage.origin, "rev-parse", "main").stdout.strip() == main_before, \
        "nothing reached origin/main"
    assert not (cage.tmp / "cage-wt" / rel).exists(), "the cage is restored"


def test_a_write_under_a_project_the_registry_does_not_name_is_refused(
        cage, agentctl, capsys):
    """platform/decisions/0097: `kb_create`/`kb_update` commit through this
    command with no pull request, so this precheck was the only gate `kb apply`
    had on a directory the registry does not admit — and on origin/main it let
    one through, creating the directory outright. `projects/brand-new/` does
    not exist in `cage`'s checkout, so this is the `pending`-name path."""
    rel = "projects/brand-new/reference/first.md"
    body = DOC.format(slug="first", title="First", body="New project.").replace(
        "project: platform", "project: brand-new")
    main_before = _git(cage.origin, "rev-parse", "main").stdout.strip()
    rc = agentctl.cmd_kb_apply(_args(rel, kw.content_sha(""), content=body))
    err = capsys.readouterr().err
    assert rc == 6, err
    assert "indexer would drop" in err and "not a project the registry names" in err, err
    assert _git(cage.origin, "rev-parse", "main").stdout.strip() == main_before, \
        "nothing reached origin/main"
    assert not (cage.tmp / "cage-wt" / rel).exists(), "the cage is restored"


# --- `kb checkout --sha-only` (CQ·96) -----------------------------------------


def _checkout_args(doc=SEEDED, holder="run-test", sha_only=False):
    return Namespace(doc=doc, holder=holder, note=None, sha_only=sha_only)


def test_sha_only_matches_the_leased_sha_and_takes_no_lease(cage, agentctl, capsys):
    """A caller that already holds the Library's own checkout only needs the
    content-sha, not a second, unrelated lease in agentctl's own store."""
    rc = agentctl.cmd_kb_checkout(_checkout_args(sha_only=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["content_sha"] == _sha_on_origin(cage, SEEDED)
    assert payload["lease"] is None
    assert kw.lease_for(SEEDED) is None


def test_the_default_checkout_still_takes_the_lease(cage, agentctl):
    rc = agentctl.cmd_kb_checkout(_checkout_args(sha_only=False))
    assert rc == 0
    assert kw.lease_for(SEEDED)["holder"] == "run-test"


def test_sha_only_reports_a_doc_absent_on_origin_and_takes_no_lease(cage, agentctl, capsys):
    """A doc not yet on main is a legitimate sha-only checkout too (`kb_create`
    reserves its path this way): `exists: false`, empty content, and still the
    sha of the empty string to pass as `--base-sha` — with no lease taken."""
    new = "projects/platform/reference/not-yet.md"
    rc = agentctl.cmd_kb_checkout(_checkout_args(doc=new, sha_only=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["exists"] is False and payload["content"] == ""
    assert payload["content_sha"] == kw.content_sha("")
    assert payload["lease"] is None
    assert kw.lease_for(new) is None


def test_sha_only_that_could_not_read_main_holds_no_lease_and_fails(
        cage, agentctl, library_identity, monkeypatch, capsys):
    """The branch `--sha-only` takes when origin/main cannot be read: its own
    stderr message, a journal row with result `unreadable`, and — since it never
    calls `kw.acquire` at all — no lease, not even a provisional one to release."""
    monkeypatch.setattr(agentctl, "_kb_library", library_identity.real)
    rc = agentctl.cmd_kb_checkout(_checkout_args(sha_only=True))
    assert rc == 1
    out, err = capsys.readouterr()
    assert out == "", "a payload was printed for a read that did not happen"
    assert f"could not read {SEEDED} from origin/main, so no sha was returned" in err
    assert "App key:" in err
    assert kw.lease_for(SEEDED) is None
    unreadable = [j for j in kw.recent_journal() if j["result"] == "unreadable"]
    assert len(unreadable) == 1


# --- the indexer's shape rule ------------------------------------------------

def test_a_path_outside_projects_is_refused_before_any_commit(cage, agentctl, capsys):
    """The bug: a path that is the frontmatter id without the `projects/` prefix
    wrote and reported ok, while the indexer ignores it forever — retrievable by
    nobody, found only by accident. The refusal must name the corrected path,
    since the two differ by exactly that prefix."""
    content = DOC.format(slug="library-protocol", title="Library Protocol",
                         body="The protocol nobody could retrieve.")
    rc = agentctl.cmd_kb_apply(_args(
        "platform/contracts/library-protocol.md", kw.content_sha(""), content=content))
    err = capsys.readouterr().err
    assert rc == 1
    assert "platform/contracts/library-protocol.md" in err
    assert "projects/platform/contracts/library-protocol.md" in err
    assert content not in _origin_content(cage, "platform/contracts/library-protocol.md")


def test_a_non_md_path_under_projects_is_refused(cage, agentctl, capsys):
    """A `.txt` under projects/ is as unretrievable as a path outside it — the
    indexer serves only `.md`, so the write must not land."""
    content = DOC.format(slug="notes", title="Notes", body="Not a doc.")
    rc = agentctl.cmd_kb_apply(_args(
        "projects/platform/reference/notes.txt", kw.content_sha(""), content=content))
    assert rc == 1
    assert content not in _origin_content(cage, "projects/platform/reference/notes.txt")
    # The hint a refusal gives must be a path that WOULD work. It used to APPEND
    # `.md`, suggesting `notes.txt.md` — itself unindexable, so a caller retrying
    # on it would hit a second refusal (round-2 review). The earlier test asserted
    # only that "notes.txt" and ".md" both appeared in the error, both trivially
    # true of the broken hint. Pin the corrected path on the hint builder itself:
    # the cage resolves a `.txt` argument as a document id and refuses it before
    # the shape guard runs, so the hint is not reachable through this input.
    assert agentctl._kb_indexable_hint("projects/platform/reference/notes.txt") \
        == "projects/platform/reference/notes.md"


def test_an_indexable_path_still_writes(cage, agentctl):
    """The guard refuses only what the indexer would ignore: the corrected path
    (a `.md` under projects/) is not collateral damage."""
    body = DOC.format(slug="library-protocol", title="Library Protocol",
                      body="The protocol, now retrievable.")
    rc = agentctl.cmd_kb_apply(_args(
        "projects/platform/reference/library-protocol.md", kw.content_sha(""), content=body))
    assert rc == 0
    assert "The protocol, now retrievable." in _origin_content(
        cage, "projects/platform/reference/library-protocol.md")


# --- the sha precondition ----------------------------------------------------


def test_a_stale_base_sha_is_refused_and_nothing_is_written(cage, agentctl, capsys):
    """The lost-update guard, and the reason the whole design has a sha at all.

    Two writers read the same doc. The first lands. The second must not silently
    overwrite it — git would happily serialize both, producing a clean history
    of a destroyed edit.
    """
    stale = _sha_on_origin(cage, SEEDED)

    # another writer lands first
    _write_doc(cage.seed, SEEDED, slug="seeded", body="Someone else got here first.")
    _git(cage.seed, "add", "-A")
    _git(cage.seed, "commit", "--quiet", "-m", "other writer")
    _git(cage.seed, "push", "--quiet", "origin", "main")

    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, stale, edits='[{"old": "Original body.", "new": "My edit."}]'))
    assert rc == 5
    assert "stale base" in capsys.readouterr().err
    content = _origin_content(cage, SEEDED)
    assert "Someone else got here first." in content
    assert "My edit." not in content


def test_the_stale_refusal_is_journaled(cage, agentctl):
    """A refusal produces no commit, so git cannot record it — that is what the
    journal is for."""
    stale = kw.content_sha("something that was never on main")
    agentctl.cmd_kb_apply(_args(
        SEEDED, stale, edits='[{"old": "Original body.", "new": "x"}]'))
    entries = [j for j in kw.recent_journal() if j["result"] == "stale"]
    assert len(entries) == 1
    assert entries[0]["source_ref"] == SEEDED


# --- policy ------------------------------------------------------------------


@pytest.mark.parametrize("provenance", ["in-session", "verifier-pass", "generated",
                                        "keel", "steward"])
def test_a_roster_path_is_refused_under_every_provenance(cage, agentctl, provenance):
    """The bootstrapping guard, end to end: no provenance may put a roster change
    on main without review, because a bad one breaks dispatch platform-wide."""
    sha = _sha_on_origin(cage, ROSTER)
    rc = agentctl.cmd_kb_apply(_args(
        ROSTER, sha, provenance=provenance,
        edits='[{"old": "Roster doc.", "new": "Changed."}]'))
    assert rc == 4
    assert "Roster doc." in _origin_content(cage, ROSTER)


@pytest.mark.parametrize("ref", [
    "PROJECTS/SHARED/AGENTS/reviewer.md",
    "Projects/Shared/Agents/reviewer.md",
])
def test_a_case_varied_roster_path_cannot_reach_main(cage, agentctl, ref):
    """End-to-end proof of the #243 security finding and its fix.

    On a case-insensitive filesystem the uppercase path opens the same inode, so
    without the fix this wrote the REAL roster file to main under a provenance
    that should never touch it.
    """
    sha = _sha_on_origin(cage, ROSTER)
    rc = agentctl.cmd_kb_apply(_args(
        ref, sha, provenance="in-session",
        edits='[{"old": "Roster doc.", "new": "Owned."}]'))
    assert rc == 4
    assert "Roster doc." in _origin_content(cage, ROSTER)
    assert "Owned." not in _origin_content(cage, ROSTER)


@pytest.mark.parametrize("ref", [
    "projects/agent-platform/../agent-platform/agents/reviewer.md",
    "projects/agent-platform/agents/../agents/reviewer.md",
    "./projects/agent-platform/agents/reviewer.md",
    "projects//agent-platform//agents//reviewer.md",
])
def test_path_traversal_cannot_evade_the_pr_only_guard(cage, agentctl, ref):
    """A `..` segment reaches the real roster file while defeating a prefix match,
    which would make the PR-only guard decorative for any caller controlling the
    argument. Both reviewers found this from different directions on #243.

    PR G's segment guard catches every case here on the string alone — including
    the doubled separator, because `/agents/` is a substring of `//agents//`,
    matching from the second slash. Normalization stays load-bearing for the
    ESCAPE check rather than for the guard: `_kb_resolve_ref` needs the normalized
    form to reject a path that leaves the knowledge root, and keeping the guard
    independent of how it happens to be spelled is what makes the next change to
    it safe (reviewer, #345, correcting the first version of this comment)."""
    sha = _sha_on_origin(cage, ROSTER)
    rc = agentctl.cmd_kb_apply(_args(
        ref, sha, provenance="steward",
        edits='[{"old": "Roster doc.", "new": "Owned."}]'))
    assert rc == 4
    assert "Owned." not in _origin_content(cage, ROSTER)


def test_a_symlink_to_a_roster_path_is_caught_by_the_canonical_check(cage, agentctl):
    """The case only the canonical layer can see.

    Here the requested path is innocuous as a STRING — normalization and case
    folding both wave it through — and it is a symlink whose target is the
    roster. Only resolving it against the filesystem, after the cage worktree
    exists, reveals what git would actually stage. This is the test that makes
    the third layer earn its place rather than merely duplicate the first two.
    """
    link = cage.seed / "projects/platform/reference/innocent.md"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to("../../agent-platform/agents/reviewer.md")
    _git(cage.seed, "add", "-A")
    _git(cage.seed, "commit", "--quiet", "-m", "add symlink")
    _git(cage.seed, "push", "--quiet", "origin", "main")

    rc = agentctl.cmd_kb_apply(_args(
        "projects/platform/reference/innocent.md", _sha_on_origin(cage, ROSTER),
        provenance="in-session",
        edits='[{"old": "Roster doc.", "new": "Owned via symlink."}]'))
    assert rc == 4
    assert "Owned via symlink." not in _origin_content(cage, ROSTER)


def test_a_symlink_to_a_non_indexable_path_is_caught_by_the_canonical_shape_check(
        cage, agentctl, capsys):
    """The indexer-shape rule has the same string-vs-filesystem gap the canonical
    policy check closes: it ran on the caller's `projects/*.md`-looking string,
    and a symlink committed in the checkout can make that path resolve to a real
    file the indexer will not serve. Only the resolved path is authoritative, so
    the shape is re-checked on it (the #243 pattern, applied to this PR's rule)."""
    note = cage.seed / "projects/platform/reference/notes.txt"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("Plain text notes.")
    link = cage.seed / "projects/platform/reference/innocent.md"
    link.symlink_to("notes.txt")
    _git(cage.seed, "add", "-A")
    _git(cage.seed, "commit", "--quiet", "-m", "add a .txt and a symlink to it")
    _git(cage.seed, "push", "--quiet", "origin", "main")

    rc = agentctl.cmd_kb_apply(_args(
        "projects/platform/reference/innocent.md",
        kw.content_sha("Plain text notes."),
        provenance="in-session",
        edits='[{"old": "Plain", "new": "Owned"}]'))
    err = capsys.readouterr().err
    assert rc == 1
    assert "resolves to projects/platform/reference/notes.txt" in err
    assert "indexer will not index" in err
    assert "Plain text notes." in _origin_content(
        cage, "projects/platform/reference/notes.txt")


@pytest.mark.parametrize("ref", ["../outside.md", "/etc/passwd.md", "../../x.md"])
def test_a_path_escaping_the_repo_is_refused(cage, agentctl, ref):
    rc = agentctl.cmd_kb_apply(_args(ref, kw.content_sha(""), content="x"))
    assert rc == 1


def test_a_forged_holder_is_refused_before_any_write(cage, agentctl, capsys):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha,
        holder="run-1\nKB-Write: update projects/agent-platform/agents/reviewer.md in-session run-1",
        edits='[{"old": "Original body.", "new": "x"}]'))
    assert rc == 1
    assert "not a valid identity" in capsys.readouterr().err
    assert "Original body." in _origin_content(cage, SEEDED)


def test_a_message_forging_a_trailer_is_refused(cage, agentctl, capsys):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha,
        message="Innocent.\nKB-Write: update projects/agent-platform/agents/x.md steward run-9",
        edits='[{"old": "Original body.", "new": "x"}]'))
    assert rc == 1
    assert "forge the audit trailer" in capsys.readouterr().err


# --- a holder shaped the way the Library's own checkout records one ----------
# (ARCH-408, issue_01M0YAS4S64P5TXN7S2C17GHF6): the Library's `_claim_owner`
# accepts any non-empty string up to 200 characters, stripped of surrounding
# whitespace, with no character whitelist — an email address, a holder with
# spaces, or one right at the 200-character ceiling. agentctl's cage must
# accept the same string and record it unaltered, so the two stores never
# disagree on who holds a document.


@pytest.mark.parametrize("holder", ["person@example.com", "Pat Holder", "a" * 200])
def test_a_holder_the_librarys_checkout_accepts_is_recorded_unaltered(
        cage, agentctl, holder):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, holder=holder,
        edits='[{"old": "Original body.", "new": "Edited."}]'))
    assert rc == 0
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    msg = _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout
    assert f"KB-Write: update {SEEDED} in-session {holder}" in msg


def test_a_holder_with_surrounding_whitespace_is_recorded_stripped(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, holder="  person@example.com  ",
        edits='[{"old": "Original body.", "new": "Edited."}]'))
    assert rc == 0
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    msg = _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout
    assert f"KB-Write: update {SEEDED} in-session person@example.com" in msg


def test_a_201_character_holder_is_refused_before_any_write(cage, agentctl, capsys):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, holder="a" * 201,
        edits='[{"old": "Original body.", "new": "x"}]'))
    assert rc == 1
    assert "not a valid identity" in capsys.readouterr().err
    assert "Original body." in _origin_content(cage, SEEDED)


def test_proposal_provenance_never_reaches_main(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, provenance="proposal",
        edits='[{"old": "Original body.", "new": "x"}]'))
    assert rc == 4
    assert "Original body." in _origin_content(cage, SEEDED)


@pytest.mark.parametrize("provenance", ["verifier-pass", "generated", "keel", "steward"])
def test_provenances_taken_off_the_direct_path_are_refused_on_an_ordinary_doc(
        cage, agentctl, provenance):
    """platform/decisions/0081: only `in-session` writes an ordinary doc directly
    now. The other four recognized values are refused end to end, not just on
    the roster path the guard above covers."""
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, provenance=provenance,
        edits='[{"old": "Original body.", "new": "x"}]'))
    assert rc == 4
    assert "Original body." in _origin_content(cage, SEEDED)


def test_an_unknown_provenance_fails_closed(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, provenance="looks-fine-to-me",
        edits='[{"old": "Original body.", "new": "x"}]'))
    assert rc == 4


@pytest.mark.parametrize("ref", [
    ROSTER,
    "projects/agent-platform/../agent-platform/agents/reviewer.md",
    "PROJECTS/AGENT-PLATFORM/AGENTS/reviewer.md",
])
def test_policy_is_checked_before_any_git_work(cage, agentctl, monkeypatch, ref):
    """A refusal must not depend on the repo being reachable — same answer online
    or off, and no cage worktree built for a write that was never going to land.

    The traversal and case variants ISOLATE the early layer. `_scribe_worktree`
    is patched to throw, so the canonical re-check that normally also catches
    them is unreachable here: if early normalization or case-folding were
    removed, the refusal would not happen, the throw would fire, and this test
    would fail. Without these two parameters, either layer could be deleted with
    every test still green — which is exactly what my first mutation run found,
    and what round-2 review named.
    """
    monkeypatch.setattr(agentctl, "_scribe_worktree",
                        lambda *a: (_ for _ in ()).throw(AssertionError("must not be called")))
    rc = agentctl.cmd_kb_apply(_args(
        ref, "whatever", provenance="steward",
        edits='[{"old": "a", "new": "b"}]'))
    assert rc == 4


# --- the write lock -----------------------------------------------------------


def test_a_held_lock_refuses_naming_kb_not_scribe_apply(cage, agentctl, monkeypatch, capsys):
    """`#578` removed `agentctl scribe apply` and `scribe verify`; the only
    callers of this lock now are `kb apply` and `kb propose`. The refusal text
    used to say `another scribe apply has held ...`, pointing whoever hits a
    wedged lock at a command that no longer exists."""
    monkeypatch.setattr(agentctl, "SCRIBE_LOCK_TIMEOUT", 0.3)
    lock_path = agentctl.SCRIBE_WORKTREE.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    marker = cage.tmp / "holder-ready"
    holder_script = (
        "import fcntl, time\n"
        f"fh = open({str(lock_path)!r}, 'w')\n"
        "fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
        f"open({str(marker)!r}, 'w').close()\n"
        "time.sleep(10)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", holder_script])
    try:
        deadline = time.monotonic() + 5
        while not marker.exists():
            assert time.monotonic() < deadline, "holder process never took the lock"
            time.sleep(0.05)

        sha = _sha_on_origin(cage, SEEDED)
        rc = agentctl.cmd_kb_apply(_args(
            SEEDED, sha, edits='[{"old": "Original body.", "new": "x"}]'))
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    err = capsys.readouterr().err
    assert rc == 1
    assert "kb apply or kb propose" in err, err
    assert "scribe apply" not in err, err


# --- content guards ----------------------------------------------------------


def test_an_anchor_that_does_not_match_uniquely_is_refused(cage, agentctl, capsys):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "not present anywhere", "new": "x"}]'))
    assert rc == 1
    assert "matches 0x" in capsys.readouterr().err
    assert "Original body." in _origin_content(cage, SEEDED)


def test_content_will_not_silently_overwrite_an_existing_doc(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, content=DOC.format(slug="seeded", title="T", body="Replaced.")))
    assert rc == 1
    assert "Original body." in _origin_content(cage, SEEDED)


def test_an_identical_write_is_a_no_op_not_an_empty_commit(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    before = _git(cage.checkout, "rev-parse", "origin/main").stdout.strip()
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Original body."}]'))
    assert rc == 0
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    assert _git(cage.checkout, "rev-parse", "origin/main").stdout.strip() == before


def test_dry_run_validates_but_writes_nothing(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    before = _git(cage.checkout, "rev-parse", "origin/main").stdout.strip()
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, dry_run=True,
        edits='[{"old": "Original body.", "new": "Edited."}]'))
    assert rc == 0
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    assert _git(cage.checkout, "rev-parse", "origin/main").stdout.strip() == before
    assert "Original body." in _origin_content(cage, SEEDED)


# --- another holder's live lease refuses the write ----------------------------
#
# operator, 2026-09-11: "The Library shouldn't go around changing docs other crews
# have checked out to work on." This was a warning until then.


def test_a_foreign_lease_refuses_the_write(cage, agentctl, capsys):
    kw.acquire(SEEDED, "someone-else")
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited."}]'))
    assert rc == 3
    assert "leased by someone-else" in capsys.readouterr().err
    assert "Original body." in _origin_content(cage, SEEDED)


def test_the_foreign_lease_refusal_is_journaled(cage, agentctl):
    kw.acquire(SEEDED, "someone-else")
    agentctl.cmd_kb_apply(_args(
        SEEDED, _sha_on_origin(cage, SEEDED),
        edits='[{"old": "Original body.", "new": "Edited."}]'))
    conn = kw._connect()
    try:
        row = conn.execute("SELECT result, detail FROM journal WHERE verb = 'apply' "
                           "ORDER BY rowid DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("leased", "someone-else")


def test_the_holders_own_lease_does_not_refuse(cage, agentctl):
    kw.acquire(SEEDED, "run-test")
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, _sha_on_origin(cage, SEEDED),
        edits='[{"old": "Original body.", "new": "Edited."}]'))
    assert rc == 0
    assert "Edited." in _origin_content(cage, SEEDED)


def test_an_expired_foreign_lease_does_not_refuse(cage, agentctl):
    """A dead session holds a doc for its lease's TTL and no longer."""
    from datetime import datetime, timedelta, timezone
    kw.acquire(SEEDED, "someone-else",
               now=datetime.now(timezone.utc) - timedelta(days=1))
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, _sha_on_origin(cage, SEEDED),
        edits='[{"old": "Original body.", "new": "Edited."}]'))
    assert rc == 0


# --- every write is made as convivy-library, and refuses without that identity --------


def test_the_direct_write_pushes_main_as_the_app_to_the_https_url(cage, agentctl, library_identity):
    """The push names the https URL, so an App token can authenticate it. It never
    names `origin`, whose ssh remote is the operator's personal key."""
    import kb_merge as KM
    sha = _sha_on_origin(cage, SEEDED)
    assert agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited body."}]')) == 0
    pushes = [c for c in library_identity.calls if c[0] == "push"]
    assert pushes == [("push", "--quiet", KM.push_url(), "HEAD:main")]


def test_the_apply_asks_for_a_push_token_and_no_pr_token(cage, agentctl, library_identity):
    """A direct write opens no PR, so it has no use for `pull_requests`."""
    sha = _sha_on_origin(cage, SEEDED)
    assert agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited body."}]')) == 0
    assert library_identity.mints == ["push"]


class _RecordingIndexer:
    """The real indexer's predicates, with the two calls that write the live index
    recorded instead of made."""

    def __init__(self, real, deferred=(), refused=()):
        self._real, self.indexed = real, []
        self.deferred, self.refused = set(deferred), set(refused)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def ensure_db(self):
        pass

    def index_paths(self, paths):
        self.indexed.append(list(paths))
        return {"deferred": [(p, "roster unreadable") for p in paths if p in self.deferred],
                "refused": [(p, "invalid status: bogus") for p in paths if p in self.refused]}


def test_both_fetches_of_a_direct_write_run_as_the_app_over_the_https_url(
        cage, agentctl, library_identity, monkeypatch):
    """The fetch that opens the cage and the one after the push both name the https
    URL and the refspec that updates `origin/main`; neither names `origin`, whose
    ssh remote is the operator's personal key (the fixture fails a call that does). The
    second one is what lets the shared checkout fast-forward and the index catch up."""
    import kb_merge as KM
    idx = _RecordingIndexer(agentctl._kb_indexer())
    monkeypatch.setattr(agentctl, "_kb_indexer", lambda: idx)
    sha = _sha_on_origin(cage, SEEDED)
    assert agentctl.cmd_kb_apply(_args(
        SEEDED, sha, no_sync=False,
        edits='[{"old": "Original body.", "new": "Edited body."}]')) == 0
    fetch = ("fetch", "--quiet", KM.push_url(), KM.MAIN_REFSPEC)
    assert [c for c in library_identity.calls if c[0] == "fetch"] == [fetch, fetch]
    assert library_identity.calls[0] == fetch, "the fetch is the first call made as the App"
    assert idx.indexed == [[SEEDED]]
    assert "Edited body." in (cage.checkout / SEEDED).read_text(), \
        "the shared checkout did not fast-forward to the pushed commit"


def test_a_pushed_write_the_index_defers_is_named_as_not_indexed(
        cage, agentctl, monkeypatch, capsys):
    """The index reports the write deferred (the indexer test covers how). The push
    stands, so the exit is 0, but the write is not in the index until a later pass
    reads the roster. That is named, not left for a caller to infer."""
    idx = _RecordingIndexer(agentctl._kb_indexer(), deferred=[SEEDED])
    monkeypatch.setattr(agentctl, "_kb_indexer", lambda: idx)
    sha = _sha_on_origin(cage, SEEDED)
    assert agentctl.cmd_kb_apply(_args(
        SEEDED, sha, no_sync=False,
        edits='[{"old": "Original body.", "new": "Edited body."}]')) == 0
    assert "Edited body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert f"kb apply: {SEEDED} is pushed but not indexed" in err, err


def test_a_pushed_write_the_index_refuses_is_named_refused_not_deferred(
        cage, agentctl, monkeypatch, capsys):
    """A refusal the index holds on its own grounds is named REFUSED, and no retry is promised
    for it. The push still stands, so exit 0. This cage never indexed the document, so there
    is no row to keep and the line says nothing about one."""
    idx = _RecordingIndexer(agentctl._kb_indexer(), refused=[SEEDED])
    monkeypatch.setattr(agentctl, "_kb_indexer", lambda: idx)
    sha = _sha_on_origin(cage, SEEDED)
    assert agentctl.cmd_kb_apply(_args(
        SEEDED, sha, no_sync=False,
        edits='[{"old": "Original body.", "new": "Edited body."}]')) == 0
    assert "Edited body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert (f"kb apply: REFUSED {SEEDED}: invalid status: bogus. The write is "
            f"pushed but not indexed.") in err, err
    assert f"{SEEDED} is pushed but not indexed" not in err, err


def test_the_direct_write_is_authored_and_committed_as_the_app_and_by_no_person(
        cage, agentctl, library_identity, monkeypatch):
    """Author AND committer. The cage's repo config names a person and so does the
    environment; neither may reach the commit, and `~/.gitconfig` is never edited."""
    import kb_merge as KM
    monkeypatch.setenv("GIT_AUTHOR_NAME", "The Operator")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "operator@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "The Operator")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "operator@example.com")
    sha = _sha_on_origin(cage, SEEDED)
    assert agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited body."}]')) == 0
    bot = f"{KM.commit_name()} <{KM.commit_email()}>"
    got = _git(cage.origin, "log", "-1", "--format=%an <%ae>%n%cn <%ce>%n%b", "main").stdout
    assert got.splitlines()[:2] == [bot, bot], got
    assert "The Operator" not in got.splitlines()[0] + got.splitlines()[1]
    # The requesting session survives as the trailer's holder.
    assert f"KB-Write: update {SEEDED} in-session run-test" in got


def test_without_the_app_identity_the_write_is_refused_and_nothing_is_left_behind(
        cage, agentctl, library_identity, monkeypatch, capsys):
    """The suite holds no App key (conftest), so the real identity refuses. The
    write must NOT fall back to the ssh remote, which would push as the operator.

    The identity is now obtained before the lock and the fetch, so a refusal
    leaves nothing at all: `_scribe_worktree`, which takes the lock, fetches and
    builds the cage, is never reached."""
    monkeypatch.setattr(agentctl, "_kb_library", library_identity.real)
    monkeypatch.setattr(agentctl, "_scribe_worktree",
                        lambda *a: (_ for _ in ()).throw(AssertionError("lock and fetch reached")))
    main_before = _git(cage.origin, "rev-parse", "main").stdout.strip()
    checkout_before = _git(cage.checkout, "rev-parse", "origin/main").stdout.strip()
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited body."}]'))
    err = capsys.readouterr().err
    assert rc == 2
    assert "cannot obtain the convivy-library App identity" in err
    assert "App key:" in err, "the refusal must say which stage failed"
    assert "does not fall back to a personal credential" in err
    assert _git(cage.origin, "rev-parse", "main").stdout.strip() == main_before
    assert _git(cage.checkout, "rev-parse", "origin/main").stdout.strip() == checkout_before
    assert library_identity.calls == []
    assert not agentctl.SCRIBE_WORKTREE.exists(), "a refusal built the cage"


def test_the_missing_identity_refusal_is_journaled(cage, agentctl, library_identity, monkeypatch):
    monkeypatch.setattr(agentctl, "_kb_library", library_identity.real)
    sha = _sha_on_origin(cage, SEEDED)
    agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited body."}]'))
    entries = [j for j in kw.recent_journal() if j["result"] == "no-identity"]
    assert len(entries) == 1 and "App key" in entries[0]["detail"]


@pytest.mark.parametrize("flag", ["no_push", "dry_run"])
def test_a_write_that_does_not_push_still_needs_the_identity_for_its_fetch(
        cage, agentctl, library_identity, monkeypatch, flag):
    """`--no-push` and `--dry-run` never push, but the fetch that opens the cage is
    made as the App now, so they refuse without it, before the lock is taken. They
    used to need none because they never called out as the App; they did fetch over
    ssh as the operator, which is the dependency this removes."""
    monkeypatch.setattr(agentctl, "_kb_library", library_identity.real)
    monkeypatch.setattr(agentctl, "_scribe_worktree",
                        lambda *a: (_ for _ in ()).throw(AssertionError("lock and fetch reached")))
    sha = _sha_on_origin(cage, SEEDED)
    assert agentctl.cmd_kb_apply(_args(
        SEEDED, sha, edits='[{"old": "Original body.", "new": "Edited body."}]',
        **{flag: True})) == 2


# --- provenance `person`: the cage, and what it refuses ----------------------
#
# A person's write needs a Cloudflare Access assertion on stdin that verifies.
# Real RS256 tokens, signed the way tests/test_access_assertion.py signs them; no
# network (the JWKS fetch is replaced) and config and cache live under tmp_path.

import io  # noqa: E402
import urllib.request  # noqa: E402

import kb_audit  # noqa: E402
from test_access_assertion import AUD, KID, TEAM, FakeResp, _openssl, b64u, make_token  # noqa: E402

PERSON = "operator@example.com"
EDIT = '[{"old": "Original body.", "new": "Edited by a person."}]'


@pytest.fixture(scope="module")
def person_key(tmp_path_factory):
    pem = tmp_path_factory.mktemp("person-rsa") / "key.pem"
    _openssl("genrsa", "-out", str(pem), "2048")
    mod = _openssl("rsa", "-in", str(pem), "-noout", "-modulus").decode().strip()
    return pem, int(mod.split("=", 1)[1], 16)


@pytest.fixture
def person(cage, monkeypatch, person_key):
    pem, n = person_key
    cfg = cage.tmp / "kb-person.json"
    cfg.write_text(json.dumps({"team_domain": TEAM, "aud": AUD, "persons": [PERSON]}))
    monkeypatch.setenv("KB_PERSON_CONFIG", str(cfg))
    monkeypatch.setenv("KB_PERSON_JWKS_CACHE", str(cage.tmp / "jwks-cache" / "access-jwks.json"))
    jwks = json.dumps({"keys": [{"kid": KID, "kty": "RSA", "n": b64u(n.to_bytes(256, "big")),
                                 "e": b64u((65537).to_bytes(3, "big"))}]}).encode()
    state = {"fail": False}

    def fake_urlopen(url, *a, **k):
        if state["fail"]:
            raise OSError("unreachable")
        return FakeResp(jwks)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("AGENTCTL_RUN_ID", raising=False)

    def present(token):
        monkeypatch.setattr(sys, "stdin", io.StringIO(token))

    return Namespace(pem=pem, state=state, present=present,
                     token=lambda **kw_: make_token(pem, **kw_))


def _person_args(sha, ref=SEEDED, **kw_):
    kw_.setdefault("edits", EDIT)
    return _args(ref, sha, provenance="person", **kw_)


def _history(cage):
    """Every commit reachable from origin, and from the cage worktree if one was
    made. An exit code cannot tell 'refused' from 'refused, then wrote something
    under another provenance'; the log can."""
    out = {"origin": _git(cage.origin, "log", "--all", "--format=%H").stdout.split()}
    wt = cage.tmp / "cage-wt"
    if (wt / ".git").exists():
        out["cage"] = _git(wt, "log", "--all", "--format=%H").stdout.split()
    return out


def test_a_person_write_with_a_valid_assertion_records_the_verified_email(cage, agentctl, person):
    person.present(person.token())
    rc = agentctl.cmd_kb_apply(_person_args(_sha_on_origin(cage, SEEDED)))
    assert rc == 0
    assert "Edited by a person." in _origin_content(cage, SEEDED)
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    msg = _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout
    # The token's email is `operator@Example.com`: what is recorded is lowercased.
    assert f"KB-Write: update {SEEDED} person run-test" in msg
    assert f"KB-Person: {PERSON}" in msg
    # The audit's own parsers read the commit the cage wrote.
    info = kb_audit.classify("docs: update", msg, is_merge=False)
    assert (info["path"], info["provenance"], info["person"]) == ("cage", "person", PERSON)
    assert kb_audit.PERSON_RE.match(kb_audit.PERSON_LINE_RE.findall(msg)[0])


def test_a_person_write_carries_no_coauthor_line_even_from_a_run(cage, agentctl, person,
                                                                   monkeypatch):
    monkeypatch.setenv("AGENTCTL_RUN_ID", "run-abcd1234")
    person.present(person.token())
    assert agentctl.cmd_kb_apply(_person_args(_sha_on_origin(cage, SEEDED))) == 0
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    msg = _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout
    assert "Co-Authored-By" not in msg


def _refused(cage, agentctl, capsys, rc_expected=8, **kw_):
    before = _history(cage)
    rc = agentctl.cmd_kb_apply(_person_args(_sha_on_origin(cage, SEEDED), **kw_))
    assert rc == rc_expected
    assert _history(cage) == before, "a refused person write left a commit behind"
    assert "Original body." in _origin_content(cage, SEEDED)
    return capsys.readouterr().err


def _rows():
    import sqlite3
    c = sqlite3.connect(kw.DB)
    try:
        return c.execute("SELECT provenance, result, detail FROM journal").fetchall()
    finally:
        c.close()


def _author_rows():
    import sqlite3
    c = sqlite3.connect(kw.DB)
    try:
        return c.execute(
            "SELECT provenance, result, author_kind, person FROM journal").fetchall()
    finally:
        c.close()


def test_no_assertion_on_stdin_exits_8(cage, agentctl, person, capsys):
    person.present("")
    err = _refused(cage, agentctl, capsys)
    assert "no-assertion" in err
    assert ("person", "refused-assertion", "no-assertion") in _rows()


def test_an_alg_with_control_text_reaches_neither_stderr_nor_the_journal(
        cage, agentctl, person, capsys):
    evil = "RS256\n\x1b[31mINJECTED\x1b[0m"
    h, p, s = person.token().split(".")
    hdr = b64u(json.dumps({"alg": evil, "kid": KID}).encode())
    person.present(f"{hdr}.{p}.{s}")
    err = _refused(cage, agentctl, capsys)
    assert "(bad-alg)" in err
    assert "INJECTED" not in err and "\x1b" not in err
    rows = _rows()
    assert ("person", "refused-assertion", "bad-alg") in rows
    assert not [r for r in rows if "INJECTED" in str(r) or "\x1b" in str(r)]


def test_an_expired_assertion_exits_8_and_writes_nothing(cage, agentctl, person, capsys):
    person.present(person.token(claims={"exp": int(time.time()) - 3600}))
    assert "expired" in _refused(cage, agentctl, capsys)


def test_a_forged_signature_exits_8(cage, agentctl, person, capsys):
    tok = person.token()
    h, p, s = tok.split(".")
    person.present(f"{h}.{p}.{s[:-4]}AAAA")
    assert "bad-signature" in _refused(cage, agentctl, capsys)


def test_an_email_outside_the_persons_allowlist_exits_8(cage, agentctl, person, capsys):
    person.present(person.token(claims={"email": "eve@example.com"}))
    err = _refused(cage, agentctl, capsys)
    assert "not-in-persons" in err
    assert "eve@example.com" not in err   # the claim is never echoed


@pytest.mark.parametrize("email", ["operator@example.com extra", "j" * 250 + "@example.com", 7])
def test_a_whitespace_or_overlong_or_non_string_email_exits_8(cage, agentctl, person, capsys,
                                                                 email):
    person.present(person.token(claims={"email": email}))
    err = _refused(cage, agentctl, capsys)
    assert any(r in err for r in ("bad-email", "no-email"))


def test_no_fallback_when_the_jwks_cannot_be_fetched_and_nothing_is_cached(
        cage, agentctl, person, capsys):
    """The no-fallback test. A failed verification must not quietly become an
    `in-session` write: exit 8, the journal records a refusal and no write, and
    neither origin nor the cage worktree gained a commit."""
    person.state["fail"] = True
    person.present(person.token())
    err = _refused(cage, agentctl, capsys)
    assert "jwks-unavailable" in err
    rows = _rows()
    assert ("person", "refused-assertion", "jwks-unavailable") in rows
    assert not [r for r in rows if r[1] == "ok"]
    assert not [r for r in rows if r[0] == "in-session"]


def test_a_person_refusal_writes_nothing_under_any_other_provenance(
        cage, agentctl, person, capsys):
    """Run the refusal, then read the history: `in-session` and every other
    provenance must be absent from it, so 'refused' cannot hide 'refused and
    wrote something else'."""
    person.present("")
    _refused(cage, agentctl, capsys)
    logs = _git(cage.origin, "log", "--all", "--format=%B").stdout
    assert "KB-Write:" not in logs


def test_person_on_a_roster_path_is_refused_by_policy_before_stdin_is_read(
        cage, agentctl, person, monkeypatch, capsys):
    class Tripwire:
        def isatty(self):
            return False

        def read(self, *a):
            raise AssertionError("stdin was read for a write policy refuses")

    monkeypatch.setattr(sys, "stdin", Tripwire())
    rc = agentctl.cmd_kb_apply(_person_args(_sha_on_origin(cage, ROSTER), ref=ROSTER))
    assert rc == 4
    assert "roster path" in capsys.readouterr().err


def test_a_message_planting_a_person_line_is_refused_at_exit_1(cage, agentctl, person, capsys):
    person.present(person.token())
    rc = agentctl.cmd_kb_apply(_person_args(
        _sha_on_origin(cage, SEEDED), message="Fine.\nKB-Person: eve@example.com"))
    assert rc == 1
    assert "KB-Person" in capsys.readouterr().err
    assert "Original body." in _origin_content(cage, SEEDED)


def test_in_session_reads_nothing_from_stdin_and_records_no_person(cage, agentctl, monkeypatch):
    class Tripwire:
        def isatty(self):
            raise AssertionError("stdin was consulted for an in-session write")

        def read(self, *a):
            raise AssertionError("stdin was read for an in-session write")

    monkeypatch.setattr(sys, "stdin", Tripwire())
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(SEEDED, sha, edits=EDIT))
    assert rc == 0
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    msg = _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout
    assert "KB-Write: update" in msg and "KB-Person" not in msg


# --- provenance `person`: the journal's typed author_kind ---------------------


def test_a_verified_person_write_is_journaled_with_the_typed_kind(cage, agentctl, person):
    person.present(person.token())
    rc = agentctl.cmd_kb_apply(_person_args(_sha_on_origin(cage, SEEDED)))
    assert rc == 0
    assert ("person", "ok", "person", PERSON) in _author_rows()


def test_an_unverified_person_attempt_is_journaled_as_agent_not_person(
        cage, agentctl, person, capsys):
    """A requested-but-unverified `person` write must not be recorded as one:
    the typed column is set only once the Access assertion actually verifies,
    never from the caller's `--provenance person` string alone."""
    person.present("")
    _refused(cage, agentctl, capsys)
    assert ("person", "refused-assertion", "agent", None) in _author_rows()


def test_an_in_session_write_is_journaled_as_agent(cage, agentctl):
    sha = _sha_on_origin(cage, SEEDED)
    rc = agentctl.cmd_kb_apply(_args(SEEDED, sha, edits=EDIT))
    assert rc == 0
    assert ("in-session", "ok", "agent", None) in _author_rows()


# --- provenance `person`: a signed save, routed to the Library
# (platform/decisions/0104) — see the section after the admission tests below,
# which reuses `_real_library_post`/`_Served` those tests define.


# --- admission: `POST /reference/admission` before every commit (CQ·96 step
# 2(c); CQ·531) --------------------------------------------------------------
#
# Each case below is a PAIR identical except for the stub's answer (CQ·96
# comment 1202): only the delta between admitting and refusing proves the
# answer is read, and the two refusal cases below isolate one clause each
# (CQ·96 comments 1203/1204), so a refusal that names both at once cannot
# pass against an implementation checking only one.


def _refuse_body(clauses: list[str], errors: list[str]) -> dict:
    """A 200 content refusal still carries `clauses_waived` (library#306's
    served signal, knowledge#974): the key is present on every 200 the
    admission handler returns, whatever `may_land` says."""
    return {"may_land": False, "errors": errors,
            "clauses_checked": ["frontmatter", "checkout"], "clauses_refused": clauses,
            "clauses_waived": []}


def _stub_admission(agentctl, monkeypatch, answer):
    """Replace `agentctl._library_post` with a stub that answers exactly one
    `/reference/admission` call with `answer` — a `(status, body)` pair, or an
    exception instance to raise — and records every call's body in `.calls`.
    Any other path reaching `_library_post` is a different bug in this test
    module, not something this stub should silently swallow."""
    calls = []

    def fake(path, name, body):
        assert path == "/reference/admission", f"unexpected Library POST: {path}"
        calls.append(body)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(agentctl, "_library_post", fake)
    return calls


def _apply_with_edit(agentctl, doc, sha, new_text, **kw_):
    return agentctl.cmd_kb_apply(_args(
        doc, sha, edits=f'[{{"old": "Original body.", "new": "{new_text}"}}]', **kw_))


def _assert_nothing_committed(cage, label: str) -> None:
    """The admission gate runs after `_scribe_worktree()` has already opened
    the cage worktree, so a refused write can still leave that worktree
    EXISTING — `_history` then grows a `cage` key it did not have before the
    call, even with no new commit in it. The fact that proves nothing landed
    is that the cage's log holds no commit `origin` lacks, not that
    `_history` is identical before and after (the same shape as
    `_assert_no_stray_cage_commit` above, for the Deck-signature refusals)."""
    hist = _history(cage)
    stray = set(hist.get("cage", [])) - set(hist["origin"])
    assert not stray, f"{label} left a commit behind: {stray}"


def test_an_admitted_write_commits(cage, agentctl, monkeypatch):
    calls = _stub_admission(agentctl, monkeypatch, (200, _admit_body()))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Admitted.")
    assert rc == 0
    assert "Admitted." in _origin_content(cage, SEEDED)
    assert len(calls) == 1


def test_a_frontmatter_only_refusal_names_frontmatter_and_writes_nothing(
        cage, agentctl, monkeypatch, capsys):
    _stub_admission(agentctl, monkeypatch,
                    (200, _refuse_body(["frontmatter"],
                                       ["audience value not in roster: nobody"])))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Refused on frontmatter.")
    assert rc == 9
    _assert_nothing_committed(cage, "a frontmatter refusal")
    assert "Original body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert "frontmatter" in err
    assert "checkout" not in err
    assert ("in-session", "refused-admission") in [(r[0], r[1]) for r in _rows()]


def test_a_checkout_only_refusal_names_checkout_and_writes_nothing(
        cage, agentctl, monkeypatch, capsys):
    _stub_admission(agentctl, monkeypatch,
                    (200, _refuse_body(["checkout"],
                                       ["no live checkout is held on platform/reference/"
                                        "seeded; take one before writing"])))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Refused on checkout.")
    assert rc == 9
    _assert_nothing_committed(cage, "a checkout refusal")
    assert "Original body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert "checkout" in err
    assert "frontmatter" not in err


def test_an_unreachable_library_refuses_and_writes_nothing(
        cage, agentctl, monkeypatch, capsys):
    _stub_admission(agentctl, monkeypatch, agentctl._LibraryUnreachable(
        "dispatch refused: the Library is unreachable (ConnectionRefusedError); "
        "cannot ask whether this write may land"))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Unreachable.")
    assert rc == 9
    _assert_nothing_committed(cage, "an unreachable-Library refusal")
    assert "Original body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert "could not be reached" in err


def test_an_admission_call_that_errors_another_way_refuses_and_writes_nothing(
        cage, agentctl, monkeypatch, capsys):
    """Distinct from the unreachable case (CQ·96 comment 1202: the two must
    not share a message) — a malformed answer, not a network failure."""
    _stub_admission(agentctl, monkeypatch, SystemExit(
        "dispatch refused: the Library answered /reference/admission with "
        "malformed JSON (ValueError); cannot ask whether this write may land"))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Errored.")
    assert rc == 9
    _assert_nothing_committed(cage, "an admission error")
    assert "Original body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert "errored" in err
    assert "could not be reached" not in err


def test_the_admission_request_carries_owner_equal_to_the_normalized_holder(
        cage, agentctl, monkeypatch):
    calls = _stub_admission(agentctl, monkeypatch, (200, _admit_body()))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Owner check.",
                          holder="  run-test  ")
    assert rc == 0
    [body] = calls
    assert body["owner"] == "run-test"


def test_the_admission_request_for_an_update_carries_the_canonical_path(
        cage, agentctl, monkeypatch):
    """`path` (library#306) is the index's `source_ref` for the document being
    written, so the Library's checkout clause binds to the document actually
    at that path rather than to whatever id the write's frontmatter claims.
    `create` is `False` here: a write over a document already on main must
    not waive the checkout clause the way a fresh document can (library#306
    round 2)."""
    calls = _stub_admission(agentctl, monkeypatch, (200, _admit_body()))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Path check.")
    assert rc == 0
    [body] = calls
    assert body["path"] == SEEDED
    assert body["create"] is False


def test_the_admission_request_for_a_new_doc_carries_its_unindexed_path(
        cage, agentctl, monkeypatch):
    """Same field, a `kb apply` that creates a document at a path nothing has
    indexed yet (the empty-sha case `test_apply_creates_a_new_doc_from_the_
    empty_sha` above exercises without an admission assertion). `create` is
    `True` here, so the Library may waive the checkout clause for a document
    the index has not caught up to yet (library#306 round 2)."""
    calls = _stub_admission(agentctl, monkeypatch, (200, _admit_body()))
    rel = "projects/platform/reference/fresh.md"
    body_doc = DOC.format(slug="fresh", title="Fresh", body="Brand new.")
    rc = agentctl.cmd_kb_apply(_args(rel, kw.content_sha(""), content=body_doc))
    assert rc == 0
    [body] = calls
    assert body["path"] == rel
    assert body["create"] is True


def test_the_admission_request_for_a_symlinked_write_carries_the_real_target(
        cage, agentctl, monkeypatch):
    """The two tests above both use a requested path that already equals its
    canonical form, so they would pass just as well if the admission call were
    handed `source_ref` (the caller's string) in place of `canonical_ref` (what
    git actually stages) — the exact library#306 bypass this PR closes. Here
    the requested path is a symlink to a different, policy-allowed, indexable
    document, the same setup
    `test_a_symlink_to_a_roster_path_is_caught_by_the_canonical_check` above
    uses to force the canonical-policy check to run on the resolved path
    rather than the string. Swapping `canonical_ref` for `source_ref` in the
    `_kb_admission_check` call inside `cmd_kb_apply` makes this assertion fail
    (verified by hand for this PR; not a swap this test performs itself).

    The write never reaches a successful commit here: `git add` on a symlink
    path whose own bytes did not change (only the file it points at did)
    stages nothing, so the commit attempted after admission fails — a
    pre-existing limitation of writing through a symlinked alias, unrelated
    to this PR. The admission call happens before that commit attempt, so
    `calls` already holds what this test is checking regardless of the run's
    final exit code."""
    link = cage.seed / "projects/platform/reference/aka.md"
    link.symlink_to("seeded.md")
    _git(cage.seed, "add", "-A")
    _git(cage.seed, "commit", "--quiet", "-m", "add a symlink to the seeded doc")
    _git(cage.seed, "push", "--quiet", "origin", "main")

    calls = _stub_admission(agentctl, monkeypatch, (200, _admit_body()))
    sha = _sha_on_origin(cage, SEEDED)
    agentctl.cmd_kb_apply(_args(
        "projects/platform/reference/aka.md", sha, provenance="in-session",
        edits='[{"old": "Original body.", "new": "Through the symlink."}]'))
    [body] = calls
    assert body["path"] == SEEDED


# --- admission: the served signal (library#306, knowledge#974 round 3) ------
#
# A Library that predates library#306 ignores `path`/`create` and answers 200
# on the frontmatter id alone, with no `clauses_waived` key. The wire ruling
# (the steward, 2026-10-22) reads that key's absence on a 200 as the amendment
# not being served — whatever `may_land` says — and refuses rather than trust
# an answer that never ran the check this PR exists to force. `clauses_waived`
# present, even `[]`, is the only shape that is trusted.


def test_a_200_missing_clauses_waived_refuses_as_not_served_even_when_admitted(
        cage, agentctl, monkeypatch, capsys):
    body = _admit_body()
    del body["clauses_waived"]
    _stub_admission(agentctl, monkeypatch, (200, body))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Blind admit.")
    assert rc == 9
    _assert_nothing_committed(cage, "a served-signal-missing admit")
    assert "Original body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert "does not serve path/create admission" in err
    assert "library#306" in err


def test_a_200_missing_clauses_waived_refuses_as_not_served_even_when_refused(
        cage, agentctl, monkeypatch, capsys):
    """The same not-served refusal, now with `may_land: false` — proving the
    check runs BEFORE `may_land` is read, rather than only on the admitted
    branch. Without the fix this would refuse too, but for the wrong reason
    (the ordinary clause-refusal message), which is why this test's own
    one-line removal below (not committed) also checks the message, not only
    the exit code."""
    body = _refuse_body(["checkout"], ["no live checkout is held"])
    del body["clauses_waived"]
    _stub_admission(agentctl, monkeypatch, (200, body))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Blind refuse.")
    assert rc == 9
    _assert_nothing_committed(cage, "a served-signal-missing refusal")
    assert "Original body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert "does not serve path/create admission" in err
    assert "library#306" in err


def test_a_200_with_clauses_waived_empty_and_may_land_true_proceeds(
        cage, agentctl, monkeypatch):
    """The served signal present, even as `[]`, and `may_land: true`: the one
    shape library#306's handler sends today for an ordinary admitted write,
    and the one this PR's check must still let through."""
    _stub_admission(agentctl, monkeypatch, (200, _admit_body(clauses_waived=[])))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Served and admitted.")
    assert rc == 0
    assert "Served and admitted." in _origin_content(cage, SEEDED)


def test_a_200_with_a_non_list_clauses_waived_refuses_as_not_served(
        cage, agentctl, monkeypatch, capsys):
    """A `clauses_waived` that is present but not a list is not the shape the
    served signal names, so it is refused the same way as an absent key."""
    _stub_admission(agentctl, monkeypatch, (200, _admit_body(clauses_waived="none")))
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Malshaped waiver.")
    assert rc == 9
    _assert_nothing_committed(cage, "a non-list clauses_waived")
    assert "Original body." in _origin_content(cage, SEEDED)
    err = capsys.readouterr().err
    assert "does not serve path/create admission" in err


# --- admission: the real JSON encoding (CQ·531, the Bosun's live check) -----
#
# Every case above stubs `agentctl._library_post` itself, so the real
# `json.dumps` call inside it — the one that crashed on an unquoted
# `last_reviewed` date before any request was sent — never ran. These cases
# restore the real `_library_post` and stub one layer further down, the
# opener `issue_client.pinned_opener()` returns, so the actual encoding runs
# and a test can read the bytes that would have gone out over the wire.


class _AdmissionOpener:
    """Stands in for `issue_client.pinned_opener()` for exactly the
    `POST /reference/admission` call `_library_post` makes. `status`/`answer`
    is what the Library answers; `.requests` keeps every `urllib.request.
    Request` actually built, so a test can read `.data` — the bytes
    `json.dumps` produced — rather than the pre-serialization dict a stub of
    `_library_post` itself would have seen."""

    def __init__(self, status=200, answer=None):
        self.status = status
        self.answer = _admit_body() if answer is None else answer
        self.requests: list = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        if self.status == 200:
            return _Served(json.dumps(self.answer).encode())
        import urllib.error
        raise urllib.error.HTTPError(
            req.full_url, self.status, "answered", None,
            io.BytesIO(json.dumps(self.answer).encode()))


class _Served(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _PersonSaveOpener:
    """Stands in for `issue_client.pinned_opener()` for exactly the
    `POST /reference/person-saves` call `_library_post` makes — the same
    shape as `_AdmissionOpener`, above, for `/reference/admission`."""

    def __init__(self, status=200, answer=None):
        self.status = status
        self.answer = {} if answer is None else answer
        self.requests: list = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        if self.status == 200:
            return _Served(json.dumps(self.answer).encode())
        import urllib.error
        raise urllib.error.HTTPError(
            req.full_url, self.status, "answered", None,
            io.BytesIO(json.dumps(self.answer).encode()))


@pytest.fixture(scope="session")
def _real_library_post(agentctl):
    """`agentctl._library_post` as the module defines it, read once per
    session the first time any test asks for it — before which every prior
    test's `monkeypatch.setattr` on it has already been undone, since none of
    them replace it any other way. The unstubbed implementation `real_
    admission` restores underneath `cage`'s own default stub."""
    return agentctl._library_post


@pytest.fixture
def real_admission(agentctl, monkeypatch, tmp_path, _real_library_post):
    """Un-stubs `agentctl._library_post` back to the real implementation —
    overriding `cage`'s own default stub, so this fixture must be requested
    AFTER `cage` in a test's parameter list — and points its transport at a
    fresh `_AdmissionOpener` instead of a live Library. A test configures the
    opener's `.status`/`.answer` and reads `.requests` from the object this
    returns."""
    token = tmp_path / "agent-platform-token"
    token.write_text("test-token\n")
    monkeypatch.setattr(agentctl.SC, "TOKEN_FILE", token)
    monkeypatch.setattr(agentctl, "_library_post", _real_library_post)
    opener = _AdmissionOpener()
    monkeypatch.setattr(issue_client, "pinned_opener", lambda: opener)
    return opener


def test_an_admitted_write_sends_last_reviewed_as_the_iso_string_the_validator_reads(
        cage, agentctl, real_admission):
    """`SEEDED`'s frontmatter carries an unquoted `last_reviewed: 2026-07-25`,
    which `yaml.safe_load` parses to a `datetime.date` — the exact shape
    `reference_admission.validate_frontmatter` on the Library side does NOT
    accept (it reads `last_reviewed` as a string only). Against the unfixed
    code this never gets far enough to assert anything: `_library_post`'s own
    `json.dumps(body)` raises `TypeError` building the request, so
    `real_admission.requests` would be empty and `rc` would be a crash, not 0."""
    sha = _sha_on_origin(cage, SEEDED)
    rc = _apply_with_edit(agentctl, SEEDED, sha, "Encoded.")
    assert rc == 0
    assert "Encoded." in _origin_content(cage, SEEDED)
    [req] = real_admission.requests
    sent = json.loads(req.data.decode("utf-8"))  # fails on the unfixed code: no request is sent
    assert sent["frontmatter"]["last_reviewed"] == "2026-07-25"  # unfixed: a `date`, not reached
    assert isinstance(sent["frontmatter"]["last_reviewed"], str)  # unfixed: not reached
    assert sent["owner"] == "run-test"


def test_an_encoding_failure_refuses_as_errored_and_writes_nothing(
        cage, agentctl, real_admission, capsys):
    """A frontmatter value this fix does not know how to coerce — unlike
    `last_reviewed`, which it does — must still refuse through the "errored"
    message and leave nothing committed, rather than escape
    `_kb_admission_check` as an unhandled `TypeError` the way the unfixed
    code's uncoerced `last_reviewed` date did (CQ·531). `!!binary` is YAML's
    own tag for bytes, which is neither a date nor anything else this fix
    coerces, so it reaches `_library_post` unencodable."""
    rel = "projects/platform/reference/binary-field.md"
    body = DOC.format(slug="binary-field", title="Binary field", body="New.").replace(
        "authors: [operator]\n", "authors: [operator]\ncustom_note: !!binary |\n  aGVsbG8=\n")
    rc = agentctl.cmd_kb_apply(_args(rel, kw.content_sha(""), content=body))
    assert rc == 9  # unfixed: the process exits non-zero on an uncaught traceback, not 9
    _assert_nothing_committed(cage, "an encoding failure")
    err = capsys.readouterr().err
    assert "errored" in err  # unfixed: a traceback on stderr, never this word
    assert "TypeError" in err  # unfixed: the traceback says this, but `cmd_kb_apply` never catches it
    assert real_admission.requests == []  # unfixed: also empty, but for the same reason the above fail


# --- provenance `person`: a signed save, routed to the Library's
# person-save route (platform/decisions/0104) --------------------------------
#
# `kb apply` no longer verifies a Deck signature or an Orient statement
# itself. For any JSON-object proof on stdin (told apart from a Cloudflare
# Access JWT by stdin's first non-whitespace byte, `{` vs anything else) it
# builds the final bytes exactly as it always has, then sends them to
# `POST /reference/person-saves` as the exact text read from stdin, unparsed,
# and lets the Library verify, commit and push inside its own service
# account (library-protocol.md §2.2's "The Library verifies, commits and
# pushes a person save"). That route is specified and not served yet, so
# every test below drives the real `cmd_kb_apply` against a FIXTURE standing
# in for it — never a real Library, never a real GitHub push. The exact
# shape of the proof (a Deck signature or an Orient statement) is immaterial
# to `kb apply`, which never parses it, so one well-formed JSON object proof
# stands in for both throughout.

PERSON_SAVE_TOKEN = "test-person-save-token"

SIGNED_SAVE_PROOF = json.dumps({
    "proof": "deck-signature", "signed_at": "2026-11-07T20:45:00Z",
    "signature": "AA==",
    "certificate": "-----BEGIN CERTIFICATE-----\nMA==\n-----END CERTIFICATE-----\n",
})


def _signed_content(body: str) -> str:
    """A whole valid document. A signed save carries the whole file, never an
    anchor edit (--edits is refused), so every test body needs the real
    frontmatter the indexer requires."""
    return DOC.format(slug="seeded", title="A doc", body=body)


def _signed_args(doc, base_sha, body, **kw_):
    kw_.setdefault("content", _signed_content(body))
    kw_.setdefault("allow_overwrite", True)
    return _args(doc, base_sha, provenance="person", **kw_)


def _present_proof(monkeypatch, raw: str):
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))


@pytest.fixture
def person_save_token(cage, agentctl, monkeypatch):
    """The token-file credential `_kb_person_save` reads, repointed at a tmp
    file so no test ever touches the real `~/.orient-control/kb-person-save-
    token`."""
    path = cage.tmp / "kb-person-save-token"
    path.write_text(PERSON_SAVE_TOKEN + "\n")
    monkeypatch.setattr(agentctl, "KB_PERSON_SAVE_TOKEN_PATH", path)
    return path


def _stub_person_save(agentctl, monkeypatch, answer):
    """Replace `agentctl._library_post` with a stub that answers exactly one
    `/reference/person-saves` call with `answer` — a `(status, body)` pair,
    or an exception instance to raise — and records every call's `(body,
    credential)` in `.calls`. A signed save asks no admission of its own, so
    `/reference/admission` must never reach this stub."""
    calls = []

    def fake(path, name, body, *, credential=None):
        assert path == "/reference/person-saves", f"unexpected Library POST: {path}"
        calls.append((body, credential))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(agentctl, "_library_post", fake)
    return calls


def _save_200(commit_sha="c" * 40, content_sha=None, content="Signed."):
    return (200, {"commit_sha": commit_sha,
                 "content_sha": content_sha or kw.content_sha(_signed_content(content))})


def test_a_signed_save_sends_exactly_the_six_keys_with_the_right_values(
        cage, agentctl, person_save_token, monkeypatch):
    calls = _stub_person_save(agentctl, monkeypatch, _save_200())
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    rc = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert rc == 0
    [(body, credential)] = calls
    assert set(body) == {"path", "base_sha", "content_b64", "message", "proof", "owner"}
    assert body["path"] == SEEDED
    assert body["base_sha"] == sha
    assert base64.b64decode(body["content_b64"]).decode("utf-8") == _signed_content("Signed.")
    assert body["message"] == (
        f"docs: update {SEEDED}\n\nWritten via `agentctl kb apply` (ARCH-408 cage).")
    assert "KB-Write:" not in body["message"] and "KB-Person:" not in body["message"]
    assert body["proof"] == SIGNED_SAVE_PROOF
    assert body["owner"] == "run-test"
    assert credential == person_save_token


def test_a_signed_save_sends_the_credential_as_a_bearer_with_the_protocol_header(
        cage, agentctl, person_save_token, monkeypatch, _real_library_post):
    """Drives the REAL `agentctl._library_post` — overriding `cage`'s own
    admission-only stub — against a fake opener, so the headers and the
    serialized body are what `urllib.request` actually built, not the
    pre-serialization dict `_stub_person_save` would have seen (the same
    shape as `real_admission`'s own test of `/reference/admission`)."""
    monkeypatch.setattr(agentctl, "_library_post", _real_library_post)
    opener = _PersonSaveOpener(answer={"commit_sha": "c" * 40,
                                       "content_sha": kw.content_sha(_signed_content("Signed."))})
    monkeypatch.setattr(issue_client, "pinned_opener", lambda: opener)
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    rc = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert rc == 0
    [req] = opener.requests
    assert req.full_url == "http://127.0.0.1:8100/reference/person-saves"
    assert req.headers.get("Library-protocol") == "1"
    assert req.headers.get("Authorization") == f"Bearer {PERSON_SAVE_TOKEN}"
    sent = json.loads(req.data.decode("utf-8"))
    assert sent["owner"] == "run-test"


def test_a_200_records_the_journal_as_person_and_prints_the_commit(
        cage, agentctl, person_save_token, monkeypatch, capsys):
    _stub_person_save(agentctl, monkeypatch, _save_200(commit_sha="c" * 40))
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    rc = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert rc == 0
    out = capsys.readouterr().out
    assert "c" * 12 in out
    rows = _author_rows()
    [row] = [r for r in rows if r[0] == "person" and r[1] == "ok"]
    assert row[2] == "person"
    assert row[3]  # a non-empty sentinel, never a guessed email
    # `kb apply` never commits or pushes locally for a signed save.
    assert _git(cage.origin, "log", "--all", "--format=%B").stdout.count("KB-Write:") == 0
    # Nothing was ever committed in the cage worktree either, so the file it
    # wrote there to validate and hash is restored, not left as an
    # uncommitted change sitting on top of that worktree's own HEAD.
    assert (cage.tmp / "cage-wt" / SEEDED).read_text() == DOC.format(
        slug="seeded", title="A doc", body="Original body.")


def test_edits_with_a_signed_proof_is_refused_before_any_network_call(
        cage, agentctl, person_save_token, monkeypatch, capsys):
    calls = _stub_person_save(agentctl, monkeypatch, AssertionError("must not be called"))
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    rc = agentctl.cmd_kb_apply(_args(SEEDED, sha, provenance="person", edits=EDIT))
    assert rc == 8
    assert "edits-not-allowed" in capsys.readouterr().err
    assert calls == []


@pytest.mark.parametrize("owner,path", [
    ("run\x1btest", SEEDED),            # ESC in owner — not whitespace, so no
                                        # earlier check (`valid_holder`'s Cc
                                        # ban) can be credited for this one.
    ("run-test", "projects/platform/reference/seed\x7fed.md"),  # DEL in path
])
def test_kb_person_save_refuses_a_control_character_before_sending(
        cage, agentctl, person_save_token, monkeypatch, owner, path):
    """Unit-level: `kb apply`'s own holder check (`valid_holder`, a wider ban
    than this one) already keeps a control character out of `owner` on every
    real call, so this drives `_kb_person_save` directly to prove its own
    check holds regardless — the one place `path` (no such earlier guard)
    actually needs it."""
    calls = _stub_person_save(agentctl, monkeypatch, AssertionError("must not be called"))
    with pytest.raises(agentctl._PersonSaveRefusal) as exc_info:
        agentctl._kb_person_save(path=path, base_sha=kw.content_sha(""),
                                 new_content="x", message="m", proof=SIGNED_SAVE_PROOF,
                                 owner=owner)
    assert exc_info.value.exit_code == 8
    assert "control character" in str(exc_info.value)
    assert calls == []


@pytest.mark.parametrize("status,body,rc,needle", [
    (403, {"error": "proof-refused", "reason": "signature"}, 8, "signature"),
    (403, {"error": "proof-refused", "reason": "not-active"}, 8, "not-active"),
    (403, {}, 8, "capability"),
    (400, {}, 1, "unusable"),
    (404, {"error": "non-canonical"}, 1, "non-canonical"),
    (404, {"error": "not-found"}, 1, "not-found"),
    (404, {}, 1, "does not yet serve"),
    (409, {"error": "held"}, 3, "held"),
    (422, {"error": "policy", "errors": ["audience value not in roster: nobody"]}, 9,
     "not in roster"),
    (503, {}, 7, "unavailable"),
])
def test_each_route_answer_maps_to_its_exit_code_and_writes_nothing(
        cage, agentctl, person_save_token, monkeypatch, capsys, status, body, rc, needle):
    _stub_person_save(agentctl, monkeypatch, (status, body))
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    got = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert got == rc
    assert needle in capsys.readouterr().err
    assert "Original body." in _origin_content(cage, SEEDED)
    expected_result = {8: "refused-assertion", 3: "leased", 9: "refused-admission"}.get(
        rc, "error")
    assert ("person", expected_result) in [(r[0], r[1]) for r in _rows()]


def test_a_stale_base_from_the_route_carries_the_current_content_sha(
        cage, agentctl, person_save_token, monkeypatch, capsys):
    current = "d" * 64
    _stub_person_save(agentctl, monkeypatch,
                      (409, {"error": "stale-base", "content_sha": current}))
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    rc = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert rc == 5
    err = capsys.readouterr().err
    assert "stale base" in err
    assert current[:12] in err
    assert ("person", "stale") in [(r[0], r[1]) for r in _rows()]


def test_a_missing_credential_file_refuses_at_exit_8_naming_the_path_and_sends_nothing(
        cage, agentctl, monkeypatch, capsys):
    missing = cage.tmp / "no-such-kb-person-save-token"
    monkeypatch.setattr(agentctl, "KB_PERSON_SAVE_TOKEN_PATH", missing)
    calls = _stub_person_save(agentctl, monkeypatch, AssertionError("must not be called"))
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    rc = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert rc == 8
    err = capsys.readouterr().err
    assert str(missing) in err
    assert calls == []
    assert "Original body." in _origin_content(cage, SEEDED)


def test_an_empty_credential_file_refuses_at_exit_8(
        cage, agentctl, person_save_token, monkeypatch, capsys):
    person_save_token.write_text("   \n")
    calls = _stub_person_save(agentctl, monkeypatch, AssertionError("must not be called"))
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    rc = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert rc == 8
    assert calls == []


def test_an_unverified_signed_save_attempt_is_journaled_as_agent_not_person(
        cage, agentctl, person_save_token, monkeypatch):
    _stub_person_save(agentctl, monkeypatch,
                      (403, {"error": "proof-refused", "reason": "not-active"}))
    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))
    assert ("person", "refused-assertion", "agent", None) in _author_rows()


def test_an_access_assertion_save_still_takes_the_local_path_unchanged(
        cage, agentctl, person, monkeypatch):
    """A Cloudflare Access assertion is not accepted by the person-save route
    (library-protocol.md §2.2); `kb apply` must never send one there."""
    def refuse_any_person_save(path, name, body, *, credential=None):
        raise AssertionError(f"an Access-assertion save must never POST {path}")

    monkeypatch.setattr(agentctl, "_library_post", lambda path, name, body, **_: (
        (200, _admit_body()) if path == "/reference/admission"
        else refuse_any_person_save(path, name, body)))
    person.present(person.token())
    rc = agentctl.cmd_kb_apply(_person_args(_sha_on_origin(cage, SEEDED)))
    assert rc == 0
    assert "Edited by a person." in _origin_content(cage, SEEDED)
    _git(cage.checkout, "fetch", "--quiet", "origin", "main")
    msg = _git(cage.checkout, "log", "-1", "--format=%B", "origin/main").stdout
    assert f"KB-Person: {PERSON}" in msg


def test_kb_apply_bootstraps_before_reading_stdin_for_person_provenance(
        cage, agentctl, person_save_token, monkeypatch):
    """Round-1 (PR 695) called `venv_bootstrap.ensure` only from inside
    `_kb_person_from_stdin`, AFTER it had already read stdin — so the re-exec
    that call could trigger (`os.execv`, which keeps the same stdin file
    descriptor at whatever position the read left it) would restart the
    process onto an already-drained pipe: the signed save or Access token was
    gone, and `kb apply --provenance person` refused as `no-assertion` having
    verified nothing. `cmd_kb_apply` now calls `ensure` itself, as its first
    action, before anything — including stdin — is touched.

    Proved here by recording the ORDER `venv_bootstrap.ensure` and
    `sys.stdin.read` are actually called in, through the real `cmd_kb_apply`
    and a real JSON-object proof (no forced re-exec needed: the ordering bug
    is in what `cmd_kb_apply` calls first, not in whether a venv swap is
    needed on this machine) — and by checking the write itself lands, the
    substance a dropped proof would have refused, not only the exit code."""
    _stub_person_save(agentctl, monkeypatch, _save_200())
    order = []
    monkeypatch.setattr(agentctl.venv_bootstrap, "ensure",
                        lambda *a, **k: order.append("ensure"))

    sha = _sha_on_origin(cage, SEEDED)
    _present_proof(monkeypatch, SIGNED_SAVE_PROOF)
    stdin, real_read = sys.stdin, sys.stdin.read

    def recording_read(*a, **k):
        order.append("stdin-read")
        return real_read(*a, **k)

    monkeypatch.setattr(stdin, "read", recording_read, raising=False)

    rc = agentctl.cmd_kb_apply(_signed_args(SEEDED, sha, "Signed."))

    assert order and order[0] == "ensure", (
        f"venv_bootstrap.ensure must run before anything reads stdin; got {order}")
    assert "stdin-read" in order
    assert rc == 0
