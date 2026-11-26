"""The KB write audit — the compensating control for self-attested provenance.

ARCH-408 accepted `in-session` writes on the condition that they get read back in
batch. This is that read-back, plus the bypass check: the invariant is that every
commit on main arrives through the cage or as a PR merge, and a commit that is
neither is something nothing else in the platform would notice.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path

import pytest

import kb_audit

TRAILER = "KB-Write: update {ref} {prov} {holder}"
SCRIBE = ("Applied via `agentctl scribe apply` (ARCH-048/081 cage). "
          "Provenance: {prov}. Guards: target under knowledge root.")

# Every test in this module must never read the operator's own real Library
# credential (platform/contracts/library-protocol §2.2's
# `reference.person_save` token) — point `signal_client.TOKEN_FILE` at a path
# that does not exist, so `fetch_signer_line` fails fast with "unreadable"
# rather than silently reading a real file, for any test that calls
# `kb_audit.audit` without its own `fetch_signer` override.
@pytest.fixture(autouse=True)
def _no_real_signer_credential(tmp_path, monkeypatch):
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", tmp_path / "no-such-token")


# The real git-SSH-signing fixtures below need `ssh-keygen` on PATH, and a git
# new enough to sign with `gpg.format=ssh` (2.34; https://github.blog/2022-08-10
# -git-2-37-2-and-friends-now-available/ landed ssh signing in 2.34). The
# `python` job's `convivy-linux` runner now installs openssh-client before
# pytest runs (see .github/workflows/ci.yml's "install openssh-client" step),
# so on CI this should never be missing.
#
# A skip exits 0 exactly like a pass, so on a developer machine lacking either
# piece these tests skip — a slower box, honestly missing the tool, is not
# this suite's problem to solve — but under CI (`CI=true`, set by GitHub
# Actions) that same absence must FAIL, or the five tests carrying this PR's
# whole guarantee (platform/decisions/0104) could go quietly unrun forever
# behind a green check, exactly the gap this PR's own body flagged.
_HAS_SSH_KEYGEN = shutil.which("ssh-keygen") is not None


def _git_version() -> tuple[int, int] | None:
    out = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
    m = re.search(r"(\d+)\.(\d+)", out.stdout)
    return (int(m.group(1)), int(m.group(2))) if m else None


_GIT_VERSION = _git_version()
_GIT_SUPPORTS_SSH_SIGNING = _GIT_VERSION is not None and _GIT_VERSION >= (2, 34)

if not _HAS_SSH_KEYGEN:
    _SSH_SIGNING_UNAVAILABLE_REASON = "ssh-keygen is not on PATH"
elif not _GIT_SUPPORTS_SSH_SIGNING:
    _SSH_SIGNING_UNAVAILABLE_REASON = (
        f"git supports gpg.format=ssh only from 2.34; found {_GIT_VERSION}")
else:
    _SSH_SIGNING_UNAVAILABLE_REASON = None


@pytest.fixture
def _ssh_signing_available():
    """Skips on a developer machine; fails under CI (see the module comment
    above `_HAS_SSH_KEYGEN`)."""
    if _SSH_SIGNING_UNAVAILABLE_REASON is None:
        return
    if os.environ.get("CI") == "true":
        pytest.fail(
            "real git SSH-signed commit fixtures are unavailable in CI: "
            f"{_SSH_SIGNING_UNAVAILABLE_REASON} — this must fail rather than "
            "skip, or the signed-commit guarantee (platform/decisions/0104) "
            "never actually runs in CI")
    pytest.skip(_SSH_SIGNING_UNAVAILABLE_REASON)


requires_ssh_signing = pytest.mark.usefixtures("_ssh_signing_available")


def _git(repo: Path, *a):
    return subprocess.run(["git", "-C", str(repo), *a],
                          capture_output=True, text=True, check=False)


# `.git/info/grafts` is deprecated (`git log` itself prints a warning) but not
# yet removed as of this platform's git (2.54.0 on macOS, 2.55.0 on the CI
# runner). Checked by BEHAVIOUR, not by version string, since the deprecation
# notice does not say which future release removes it outright: a grafts
# entry declaring a commit a root (no parents) either collapses a
# first-parent walk to just that commit, or it does nothing at all.
def _grafts_are_honoured() -> bool:
    with tempfile.TemporaryDirectory() as d:
        r = Path(d)
        _git(r, "init", "-q", "--initial-branch=main")
        _git(r, "config", "user.email", "t@example.com")
        _git(r, "config", "user.name", "T")
        (r / "f").write_text("a")
        _git(r, "add", "-A")
        _git(r, "commit", "--quiet", "-m", "a")
        (r / "f").write_text("b")
        _git(r, "add", "-A")
        _git(r, "commit", "--quiet", "-m", "b")
        sha_b = _git(r, "rev-parse", "HEAD").stdout.strip()
        (r / ".git" / "info" / "grafts").write_text(f"{sha_b}\n")
        out = _git(r, "log", "--format=%H", "main").stdout.split()
        return out == [sha_b]


_GRAFTS_HONOURED = _grafts_are_honoured()


@pytest.fixture
def _grafts_available():
    """Skips on a developer machine; fails under CI — same convention as
    `_ssh_signing_available` above, so a future git that drops `.git/info/
    grafts` cannot silently stop the grafts half of this guarantee
    (platform/decisions/0104) from being tested."""
    if _GRAFTS_HONOURED:
        return
    if os.environ.get("CI") == "true":
        pytest.fail(
            "this git build no longer honours .git/info/grafts — the "
            "refs/replace coverage still applies, but the grafts half of "
            "platform/decisions/0104's threat model is untested on CI")
    pytest.skip("this git build no longer honours .git/info/grafts")


requires_grafts = pytest.mark.usefixtures("_grafts_available")


def _ssh_keypair(tmp_path: Path, name: str) -> tuple[Path, str]:
    """A throwaway ed25519 keypair under `tmp_path`, and its public half as one
    `<type> <base64>` token (no comment), for building a fixture
    `allowed_signers` line."""
    priv = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(priv)],
                  check=True, capture_output=True, text=True)
    kind, b64 = priv.with_suffix(".pub").read_text().split()[:2]
    return priv, f"{kind} {b64}"


@pytest.fixture
def library_key(tmp_path):
    """A throwaway keypair standing in for the Library's own commit-signing
    key, and the one-line `allowed_signers` the fixture signer route serves
    for it (library-protocol §2.2's `GET /reference/person-saves/signer`)."""
    priv, pub = _ssh_keypair(tmp_path, "library-key")
    return {"priv": priv, "line": f'convivy-library namespaces="git" {pub}'}


@pytest.fixture
def other_key(tmp_path):
    """A second throwaway keypair that is NOT the Library's, for the "signed
    by any other key" case."""
    priv, _pub = _ssh_keypair(tmp_path, "other-key")
    return {"priv": priv}


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "kb"
    r.mkdir()
    _git(r, "init", "--quiet", "--initial-branch=main")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "T")
    (r / "projects" / "company" / "briefs").mkdir(parents=True)
    (r / "projects/company/briefs/seed.md").write_text("x")
    _git(r, "add", "-A")
    # The seed carries a trailer so the fixture starts from a CLEAN baseline.
    # An unsigned seed is itself a bypass by the audit's definition — correctly,
    # which is why it has to be signed here rather than filtered in assertions.
    _git(r, "commit", "--quiet", "-m",
         "seed\n\n" + TRAILER.format(ref="projects/company/briefs/seed.md",
                                       prov="generated", holder="run-seed"))
    return r


def _path_for(subject: str, prov: str = "") -> str:
    """The repo-relative doc a fixture commit writes.

    Two rules the fixtures must respect, because corroboration checks them and
    would otherwise flag the fixtures themselves: a trailer must NAME the file
    its commit actually changed, and `generated` may only touch a registered
    generator path. A fixture that ignores either is a forgery by the audit's
    own definition — which is the point, so it is modelled honestly here and
    violated deliberately in the forgery tests.
    """
    slug = subject[:20].replace(" ", "-").replace("/", "-")
    if prov.startswith("generated"):
        return f"projects/company/briefs/{slug}.md"
    return f"projects/acme/decisions/{slug}.md"


def _commit(repo: Path, subject: str, body_tmpl: str = "", *, prov: str = "",
            holder: str = "run-1", ref: str | None = None, key_path: Path | None = None):
    """`key_path`, when given, signs the commit with git's SSH format under
    that key — standing in for a commit the Library signed (library-protocol
    §2.2). `None` (every caller but the signing tests) makes a plain,
    unsigned commit, as before."""
    rel = _path_for(subject, prov)
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(subject)
    body = body_tmpl.format(prov=prov, holder=holder, ref=ref or rel) if body_tmpl else ""
    full_message = f"{subject}\n\n{body}" if body else subject
    _git(repo, "add", "-A")
    if key_path is not None:
        _git(repo, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key_path}",
             "commit", "--quiet", "-S", "-m", full_message)
    else:
        _git(repo, "commit", "--quiet", "-m", full_message)
    return rel


# --- classification ----------------------------------------------------------


def test_a_cage_commit_is_recognised_by_its_trailer():
    out = kb_audit.classify("docs: x", TRAILER.format(ref="projects/acme/decisions/0001-x.md", prov="in-session", holder="run-7"),
                            is_merge=False)
    assert out["path"] == "cage"
    assert out["provenance"] == "in-session"
    assert out["holder"] == "run-7"


def test_a_holder_with_spaces_is_still_recognised_by_its_trailer():
    """`kb_writes.valid_holder` accepts a holder containing spaces (ARCH-408,
    issue_01M0YAS4S64P5TXN7S2C17GHF6) and the trailer records it unaltered, so the
    trailer regex's `holder` group must capture the rest of the line rather than
    one whitespace-delimited token — otherwise this reads as `unsigned`, a false
    bypass report on a legitimate write."""
    out = kb_audit.classify(
        "docs: x",
        TRAILER.format(ref="projects/acme/decisions/0001-x.md", prov="in-session",
                       holder="Pat Holder"),
        is_merge=False)
    assert out["path"] == "cage"
    assert out["holder"] == "Pat Holder"


def test_a_legacy_scribe_commit_is_not_reported_as_a_bypass():
    """The legacy cage predates the trailer and signs in prose. Counting those as
    bypasses would have produced 33 false positives in the first real week, and
    an audit that cries wolf teaches everyone to skip it — which is strictly
    worse than not having one."""
    out = kb_audit.classify("docs: x", SCRIBE.format(prov="agreed in-session (ARCH-081)"),
                            is_merge=False)
    assert out["path"] == "scribe"
    assert out["provenance"] == "in-session"


def test_the_legacy_verifier_provenance_maps_onto_the_same_vocabulary():
    """One vocabulary in the report whichever cage wrote the commit, so a reader
    need not know which era it came from to know whether it was attested."""
    out = kb_audit.classify("docs: x", SCRIBE.format(prov="kb-sync-verifier PASS (run-3)"),
                            is_merge=False)
    assert out["provenance"] == "verifier-pass"


@pytest.mark.parametrize("prov", ["steward", "keel"])
def test_a_legacy_steward_or_keel_trailer_is_still_recognised_by_its_trailer(prov):
    """platform/decisions/0081 took `steward` and `keel` off the direct-write path
    on 2026-09-13, but the audit judges a commit by the policy in force when it was
    made — not by today's policy. Neither value's history changes retroactively."""
    out = kb_audit.classify(
        "docs: x", TRAILER.format(ref="projects/acme/decisions/0001-x.md",
                                   prov=prov, holder="run-7"),
        is_merge=False)
    assert out["path"] == "cage"
    assert out["provenance"] == prov


def test_a_merge_is_the_pr_path():
    out = kb_audit.classify("Merge pull request #12", "", is_merge=True)
    assert out["path"] == "pr" and out["provenance"] is None


def test_an_unsigned_commit_is_a_bypass():
    out = kb_audit.classify("docs: something", "no signature here", is_merge=False)
    assert out["path"] == "unsigned"


# --- the walk ----------------------------------------------------------------


def test_audit_separates_attested_writes_from_bypasses(repo):
    _commit(repo, "cage in-session", TRAILER, prov="in-session")
    _commit(repo, "cage generated", TRAILER, prov="generated")
    _commit(repo, "legacy scribe", SCRIBE, prov="agreed in-session (ARCH-081)")
    _commit(repo, "a bypass", "pushed straight to main")

    res = kb_audit.audit(since="30.days", ref="main", root=repo)

    assert [c["subject"] for c in res["unsigned"]] == ["a bypass"]
    attested = sorted(c["subject"] for c in res["attested"])
    assert attested == ["cage in-session", "legacy scribe"]
    # `generated` rests on a path allowlist, not an attestation, so it is counted
    # but not surfaced for review. Three cage writes: the two here and the
    # fixture's signed seed.
    assert res["counts"]["cage"] == 3


def test_a_merged_pr_counts_once_rather_than_per_branch_commit(repo):
    """First-parent, deliberately. A PR's individual commits were reviewed as
    part of that PR; listing them would swamp the report with work that already
    had eyes on it."""
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "branch work one")
    _commit(repo, "branch work two")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-q", "feature", "-m", "Merge pull request #1")

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["counts"].get("pr") == 1
    assert res["unsigned"] == [], "branch commits must not read as bypasses"


def test_an_unreadable_ref_reports_rather_than_raising(repo):
    res = kb_audit.audit(since="30.days", ref="no-such-ref", root=repo)
    assert res["error"] and res["commits"] == []


# --- forged claims -----------------------------------------------------------
#
# The trailer is prose and nothing binds it to the commit, so a writer with push
# access can forge one. The dangerous forgery is NOT a fake `in-session` — that
# still surfaces in the attested list where a human skims it — but a fake
# non-attested provenance, which would land in neither list and only bump a
# count. Corroboration answers each by checking the claim against what the commit
# actually changed (security review, #248).


def test_a_forged_generated_claim_on_a_path_no_generator_owns_is_a_bypass(repo):
    """The evasion named in review: claim `generated`, land in no list."""
    rel = "projects/acme/decisions/smuggled.md"
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("smuggled content")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m",
         "docs: innocuous\n\n" + TRAILER.format(ref=rel, prov="generated", holder="run-fake"))

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert [c["sha"] for c in res["unsigned"]], "a forged `generated` claim vanished"
    assert "no registered generator owns" in res["unsigned"][0]["why"]


@pytest.mark.parametrize("rel", [
    "projects/company/briefs/ai-transformation-briefing-2026-07-31.md",
    "projects/platform/briefs/ai-engineering-briefing-2026-07-31.md",
    # The step-5 destinations, granted before the briefs move (PR #341).
    "projects/company/briefs/ai-transformation-briefing-2026-08-01.md",
    "projects/platform/briefs/ai-engineering-briefing-2026-08-01.md",
])
def test_an_honest_generated_write_to_a_registered_brief_path_is_sanctioned(repo, rel):
    """The other half of the check above, and the half that decides whether the
    audit cries wolf. `generated` is bounded by path; a write INSIDE the bound must
    read as sanctioned, at the new locations as well as the old.

    Without this, widening the cage for step 5 would have left every legitimate
    brief written to `company/` or `platform/` reported as a bypass — and this
    module's docstring names that as worse than no audit, because it turns a real
    signal into noise someone learns to skip (security-reviewer, PR #341)."""
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("the day's brief")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m",
         "docs: brief\n\n" + TRAILER.format(ref=rel, prov="generated", holder="run-real"))

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert not res["unsigned"], (
        f"a legitimate generated write to {rel} was reported as a bypass: "
        f"{res['unsigned'][0]['why'] if res['unsigned'] else ''}")


def test_a_trailer_naming_a_file_the_commit_did_not_touch_is_a_bypass(repo):
    """A forger's easiest move is to name some innocuous doc while changing
    something else. The claim is checkable against the commit itself."""
    rel = "projects/acme/decisions/actually-changed.md"
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("the real change")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m",
         "docs: looks fine\n\n" + TRAILER.format(
             ref="projects/acme/decisions/something-else.md",
             prov="verifier-pass", holder="run-fake"))

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"], "a trailer naming an untouched file vanished"
    assert "did not change" in res["unsigned"][0]["why"]


@pytest.mark.parametrize("rel", [
    "projects/agent-platform/agents/reviewer.md",
    "projects/knowledge/profiles/daytime.yaml",
    # A roster path in a project this list does not name. PR G made the guard a
    # `/agents/` SEGMENT, so the audit follows the roster wherever it is re-filed
    # instead of needing an edit here first — which is the failure the step-5
    # re-file would otherwise have produced twice, once in the cage and once here.
    "projects/some-future-project/agents/reviewer.md",
    # Case variants. macOS is case-insensitive, so these open the same inodes as
    # the lowercase forms; the audit's own copy of this rule compared
    # case-SENSITIVELY and waved them through until it started calling
    # kb_writes.is_pr_only (PR #341).
    "projects/AGENT-PLATFORM/AGENTS/reviewer.md",
    "projects/Agent-Platform/Agents/reviewer.md",
])
def test_a_pr_only_path_outside_a_pr_is_a_bypass_whatever_it_claims(repo, rel):
    """The strongest check, because it is an invariant rather than a heuristic:
    roster and profile paths are PR-only under EVERY provenance, so arriving any
    other way is unsanctioned no matter what the trailer says."""
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("changed")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m",
         "docs: roster tweak\n\n" + TRAILER.format(ref=rel, prov="verifier-pass",
                                                   holder="run-fake"))

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"], f"a direct write to {rel} was not flagged"
    assert "PR-only path" in res["unsigned"][0]["why"]


def test_a_forged_scribe_signature_still_faces_the_path_invariant(repo):
    """The legacy prose signature is even easier to forge than the trailer, so
    the invariant check runs before the cage/scribe distinction matters."""
    rel = "projects/agent-platform/agents/coder.md"
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("changed")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m",
         "docs: x\n\n" + SCRIBE.format(prov="kb-sync-verifier PASS (run-fake)"))

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"] and "PR-only path" in res["unsigned"][0]["why"]


def test_a_second_file_smuggled_beside_a_legitimate_ref_is_a_bypass(repo):
    """`ref in changed` alone leaves "the ref matches AND there is more" — name a
    legitimate doc, smuggle a second file alongside it, pass every other check.

    The counter is an invariant rather than a guess: both cages stage exactly one
    path, so a multi-file commit carrying a cage signature could not have been
    written by one. Confirmed across 60 days of the real corpus (security review,
    #248).
    """
    named = "projects/acme/decisions/legitimate.md"
    smuggled = "projects/acme/decisions/smuggled.md"
    for rel in (named, smuggled):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("content")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m",
         "docs: legitimate\n\n" + TRAILER.format(ref=named, prov="in-session",
                                                 holder="run-1"))

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"], "a smuggled second file passed unnoticed"
    assert "stages one file" in res["unsigned"][0]["why"]


def test_a_signature_on_an_empty_commit_is_not_accepted(repo):
    """It wrote nothing, so no content bypassed anything — but the signature is
    still a false claim, and the audit should not accept one."""
    _git(repo, "commit", "--quiet", "--allow-empty", "-m",
         "docs: nothing\n\n" + TRAILER.format(ref="projects/acme/decisions/x.md",
                                              prov="verifier-pass", holder="run-fake"))
    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"] and "changed no files" in res["unsigned"][0]["why"]


def test_an_unsigned_commit_is_not_relabelled_by_the_single_file_check(repo):
    """An already-unsigned commit must keep its own reason. Reporting "a cage
    commit stages one file" for something carrying no signature at all would
    describe the wrong problem."""
    for rel in ("projects/acme/decisions/a.md", "projects/acme/decisions/b.md"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "docs: two files, no signature")

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"]
    assert not res["unsigned"][0].get("why"), "an unsigned commit gained a cage-specific reason"


def test_an_honest_cage_write_is_not_flagged(repo):
    """The other half: corroboration must not turn legitimate writes into noise,
    which is the failure that would make the whole report ignorable."""
    _commit(repo, "honest generated", TRAILER, prov="generated")
    _commit(repo, "honest in-session", TRAILER, prov="in-session")
    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"] == []


@pytest.mark.parametrize("prov", ["steward", "keel"])
def test_a_historical_steward_or_keel_write_still_reads_as_sanctioned(repo, prov):
    """8 `KB-Write:` trailers already on the knowledge repo's main name `steward`
    and 3 journal rows name `keel` — commits that were legitimate direct writes
    under the policy in force when they landed. platform/decisions/0081 refuses
    new callers of either, but must not turn that old, honest history into a
    reported bypass."""
    _commit(repo, f"legacy {prov} write", TRAILER, prov=prov)
    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"] == []
    assert prov not in [c["provenance"] for c in res["attested"]], (
        f"`{prov}` is not `in-session` and must not be reported as attested")


# --- `person` ----------------------------------------------------------------

PERSON = TRAILER + "\nKB-Person: {person}"


def _person_commit(repo, subject, body, *, key_path: Path | None = None):
    """`key_path`, when given, signs the commit with git's SSH format under
    that key — standing in for a commit the Library signed (library-protocol
    §2.2). `None` (the forgery tests below) makes a plain, unsigned commit."""
    rel = _path_for(subject)
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(subject)
    _git(repo, "add", "-A")
    full_message = (f"{subject}\n\n" +
                    body.format(ref=rel, prov="person", holder="operator-example-com"))
    if key_path is not None:
        _git(repo, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key_path}",
             "commit", "--quiet", "-S", "-m", full_message)
    else:
        _git(repo, "commit", "--quiet", "-m", full_message)
    return rel


@requires_ssh_signing
def test_a_person_write_with_its_person_line_is_attested_and_names_who(repo, library_key):
    """A `KB-Person:` commit is attested only once it is also Library-signed
    (platform/decisions/0104) — the fixture now signs it with the Library's
    own test key and serves that key's line as the fixture signer route."""
    _person_commit(repo, "typed in the editor",
                   PERSON.replace("{person}", "operator@example.com"),
                   key_path=library_key["priv"])
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res["unsigned"] == []
    assert res["not_isolated"] == []
    assert [c["subject"] for c in res["attested"]] == ["typed in the editor"]
    assert res["attested"][0]["person"] == "operator@example.com"
    assert "person=operator@example.com" in kb_audit.render(res)


@pytest.mark.parametrize("body", [
    TRAILER,
    # A line with a second token is not a well-formed `KB-Person:` line.
    PERSON.replace("{person}", "operator@example.com extra"),
    # Garbage that is one token but not an email.
    PERSON.replace("{person}", "x"),
    PERSON.replace("{person}", "-"),
    PERSON.replace("{person}", "null"),
    # Control and bidi characters must never reach the report.
    PERSON.replace("{person}", "operator@example.com\x1b[31m"),
    PERSON.replace("{person}", "\x1b[2Joperator@example.com"),
    PERSON.replace("{person}", "operator@example.com\u202e"),
    # Exactly one line: two valid ones, or a valid one beside a garbage one.
    PERSON.replace("{person}", "operator@example.com") + "\nKB-Person: other@example.com",
    PERSON.replace("{person}", "operator@example.com") + "\nKB-Person: x",
    "prose\nKB-Person: other@example.com\n" + PERSON.replace("{person}", "operator@example.com"),
])
def test_a_person_claim_without_a_well_formed_person_line_is_a_bypass(repo, body):
    _person_commit(repo, "forged person", body)
    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert [c["subject"] for c in res["unsigned"]] == ["forged person"]
    assert "KB-Person" in res["unsigned"][0]["why"]


@requires_ssh_signing
def test_only_a_person_commit_carries_a_person(repo, library_key):
    """A stray `KB-Person:` line still gets its signature checked, whatever
    provenance the commit claims (`audit` triggers on the line, not on the
    claim) — so this fixture has to be Library-signed too, to isolate what
    the test is actually about: that the PARSED `person` FIELD stays gated on
    provenance `person`, independent of signing."""
    _commit(repo, "agent word", TRAILER + "\nKB-Person: operator@example.com", prov="in-session",
            key_path=library_key["priv"])
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res["unsigned"] == []
    assert [c["subject"] for c in res["attested"]] == ["agent word"]
    assert not res["attested"][0].get("person")
    assert "person=" not in kb_audit.render(res)


@requires_ssh_signing
def test_the_report_says_claim_not_fact(repo, library_key):
    _person_commit(repo, "typed", PERSON.replace("{person}", "operator@example.com"),
                   key_path=library_key["priv"])
    text = kb_audit.render(kb_audit.audit(since="30.days", ref="main", root=repo,
                                          fetch_signer=lambda: (library_key["line"], None)))
    assert "claim" in text and "these reached main" not in text


def test_an_in_session_commit_is_unaffected_by_the_person_check(repo):
    _commit(repo, "plain in-session", TRAILER, prov="in-session")
    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res["unsigned"] == []
    assert [c["subject"] for c in res["attested"]] == ["plain in-session"]


# --- `KB-Person:` counts only on a commit the Library signed (0104) ----------
#
# A `KB-Person:` commit that passes every corroboration check above still
# only claims a person wrote it. These five show the audit verifies that
# claim against a real git SSH signature, checked against what the Library's
# own fixture signer route serves — never a copy this test suite could
# tamper with on its own.

PERSON_WITH_BOUNDARY_NONE = PERSON + "\nKB-Person-Boundary: none"


@requires_ssh_signing
def test_a_library_signed_person_commit_is_accepted(repo, library_key):
    _person_commit(repo, "a Library-signed save",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res["unsigned"] == []
    assert res["not_isolated"] == []
    assert res["person_unjudged"] is None


@requires_ssh_signing
def test_an_unsigned_person_commit_is_flagged(repo, library_key):
    _person_commit(repo, "typed, never signed",
                   PERSON.replace("{person}", "person@example.test"))
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert [c["subject"] for c in res["unsigned"]] == ["typed, never signed"]
    assert "signature is not the Library's" in res["unsigned"][0]["why"]
    assert not res["unsigned"][0].get("unjudged")


@requires_ssh_signing
def test_a_person_commit_signed_by_another_key_is_flagged(repo, library_key, other_key):
    _person_commit(repo, "typed, wrong key",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=other_key["priv"])
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert [c["subject"] for c in res["unsigned"]] == ["typed, wrong key"]
    assert "signature is not the Library's" in res["unsigned"][0]["why"]


@requires_ssh_signing
def test_a_signed_commit_with_boundary_none_is_reported_not_isolated(repo, library_key):
    _person_commit(repo, "signed, no account boundary",
                   PERSON_WITH_BOUNDARY_NONE.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res["unsigned"] == [], "a validly signed commit is not a bypass"
    assert [c["subject"] for c in res["not_isolated"]] == ["signed, no account boundary"]
    assert "NOT ISOLATED" in kb_audit.render(res)


@requires_ssh_signing
def test_verify_person_commit_pins_gpg_ssh_program_against_a_hijacked_verifier(
        repo, library_key, other_key):
    """A git config this call did not pass through its own `-c` flags — the
    knowledge checkout's own `.git/config`, writable by any process running
    as the operator — can set `gpg.ssh.program` to a script that reports
    every signature good. `_verify_person_commit` must pin that key too, or
    `git verify-commit`'s exit code reflects the hijacked program's answer
    rather than a real check against the Library's signer (platform/
    decisions/0104's threat model; reviewer, PR 1157 round 1). The commit
    here is signed by `other_key`, never the Library's — a hijacked verifier
    that always says "good" must not let it through."""
    _person_commit(repo, "typed, wrong key, hijacked verifier",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=other_key["priv"])
    # Set after the commit is made and signed with the real `ssh-keygen` —
    # `gpg.ssh.program` governs signing too, and the fake below only answers
    # a verify call, so setting it any earlier would break the fixture's own
    # commit rather than exercise what this test is about.
    fake_verifier = repo / "fake-ssh-keygen.sh"
    fake_verifier.write_text(
        "#!/bin/bash\n"
        'echo \'Good "git" signature for a-fake-principal with ED25519 key '
        "SHA256:fake trusted fully'\n"
        "exit 0\n")
    fake_verifier.chmod(0o755)
    _git(repo, "config", "gpg.ssh.program", str(fake_verifier))
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert [c["subject"] for c in res["unsigned"]] == [
        "typed, wrong key, hijacked verifier"], (
        "a hijacked gpg.ssh.program must not let an unapproved key verify")


@requires_ssh_signing
def test_verify_person_commit_pins_ssh_keygen_by_absolute_path_against_a_hijacked_path(
        repo, library_key, other_key, tmp_path, monkeypatch):
    """`gpg.ssh.program=ssh-keygen` (round 1) pins which CONFIG VALUE git
    reads, not which BINARY that bare name resolves to: git looks it up on
    `PATH` the same way `execvp` does. The weekly job's own `launchd/
    com.convivy.weekly-kb-audit.plist` puts `~/.local/bin` and
    `/opt/homebrew/bin` ahead of `/usr/bin` on `PATH`, both writable by any
    process running as the operator — platform/decisions/0104's own threat
    model (reviewer + security-reviewer, PR 1157 round 2). `SSH_KEYGEN` must
    be pinned by absolute path, or a program named `ssh-keygen` placed ahead
    of the real one on `PATH` decides every commit's verdict. The commit
    here is signed by `other_key`, never the Library's; a hijacked `PATH`
    that always says "good" must not let it through."""
    _person_commit(repo, "typed, wrong key, hijacked PATH",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=other_key["priv"])
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_keygen = fake_bin / "ssh-keygen"
    fake_keygen.write_text(
        "#!/bin/bash\n"
        'echo \'Good "git" signature for convivy-library with ED25519 key '
        "SHA256:fake trusted fully'\n"
        "exit 0\n")
    fake_keygen.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert [c["subject"] for c in res["unsigned"]] == [
        "typed, wrong key, hijacked PATH"], (
        "an ssh-keygen placed ahead on PATH must not let an unapproved key verify")


@requires_ssh_signing
def test_verify_person_commit_pins_git_by_absolute_path_against_a_hijacked_path(
        repo, library_key, other_key, tmp_path, monkeypatch):
    """The `git` run itself is resolved through the same `PATH` the
    `ssh-keygen` pin above closes: a `git` placed ahead of the real one
    would decide `verify-commit`'s result no matter which `-c` flags this
    call carries, since those flags are only ever interpreted by whichever
    binary that name resolves to (reviewer's own framing: "A git placed
    first on PATH could print a good-signature result for any commit"; PR
    1157 round 2). The fake below passes every other subcommand through to
    the real `/usr/bin/git` — `_git()`'s other calls (`log`, `show`) stay
    correct either way, since this PR pins only the verify-commit call — and
    fakes just `verify-commit`, mirroring the realistic attack: one that
    stays quiet everywhere else so it goes unnoticed."""
    _person_commit(repo, "typed, wrong key, hijacked git on PATH",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=other_key["priv"])
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/bash\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "verify-commit" ]; then\n'
        "    echo 'Good \"git\" signature for convivy-library with ED25519 key "
        "SHA256:fake trusted fully'\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
        'exec /usr/bin/git "$@"\n')
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert [c["subject"] for c in res["unsigned"]] == [
        "typed, wrong key, hijacked git on PATH"], (
        "a git placed ahead on PATH must not let an unapproved key verify")


@requires_ssh_signing
@pytest.mark.skipif(sys.platform != "darwin",
                    reason="DEVELOPER_DIR only redirects /usr/bin/git's Command Line "
                           "Tools dispatch stub, which exists only on macOS")
def test_verify_person_commit_scrubs_developer_dir_against_a_hijacked_dispatch(
        repo, library_key, other_key, tmp_path, monkeypatch):
    """`GIT`'s absolute-path pin names `/usr/bin/git`, but on macOS that path is
    itself the Command Line Tools dispatch STUB: it hands off to `xcrun git`,
    which runs whichever actual binary sits under the directory `DEVELOPER_DIR`
    names. A process running as the operator can set `DEVELOPER_DIR` for every
    launchd job with `launchctl setenv`, no root needed — the same threat model
    as the PATH-hijack tests above (platform/decisions/0104; reviewer +
    security-reviewer, PR 1157 round 3). The fake developer directory below
    makes `xcrun git ...` run a planted binary that always reports a good
    signature; `_verify_person_commit` must still reject the commit, which is
    signed by `other_key`, never the Library's, because its scrubbed
    environment carries no `DEVELOPER_DIR` for the real `/usr/bin/git` stub to
    read."""
    _person_commit(repo, "typed, wrong key, hijacked DEVELOPER_DIR",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=other_key["priv"])
    fake_dev = tmp_path / "fake-developer-dir"
    fake_bin = fake_dev / "usr" / "bin"
    fake_bin.mkdir(parents=True)
    fake_xcrun = fake_bin / "xcrun"
    fake_xcrun.write_text(
        "#!/bin/bash\n"
        'tool="$1"; shift\n'
        'exec "$(dirname "$0")/fake-$tool" "$@"\n')
    fake_xcrun.chmod(0o755)
    # Fakes only `verify-commit`, mirroring the realistic attack (same
    # shape as the PATH-hijack `fake_git` above): `audit()`'s own `log` and
    # `show` calls also run `/usr/bin/git`, so they also dispatch through
    # this fake while `DEVELOPER_DIR` is set, and must still reach the real
    # binary to produce real history for `audit()` to walk. `env -u
    # DEVELOPER_DIR` on the forwarding call breaks what would otherwise be
    # infinite recursion back into this same stub.
    fake_git = fake_bin / "fake-git"
    fake_git.write_text(
        "#!/bin/bash\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "verify-commit" ]; then\n'
        "    echo 'Good \"git\" signature for convivy-library with ED25519 key "
        "SHA256:fake trusted fully'\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
        'exec env -u DEVELOPER_DIR /usr/bin/git "$@"\n')
    fake_git.chmod(0o755)
    monkeypatch.setenv("DEVELOPER_DIR", str(fake_dev))
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert [c["subject"] for c in res["unsigned"]] == [
        "typed, wrong key, hijacked DEVELOPER_DIR"], (
        "DEVELOPER_DIR must not let a hijacked dispatch stub report a forged signature")


@requires_ssh_signing
def test_verify_person_commit_ignores_a_git_config_env_override(
        repo, library_key, other_key, tmp_path, monkeypatch):
    """`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0` set
    `gpg.ssh.program` from the environment, without touching any config file —
    confirmed by hand that command-line `-c` still outranks it, but
    `_verify_person_commit`'s scrubbed environment means this call never sees
    the override in the first place, so the outcome does not rest on that
    precedence rule continuing to hold. The commit is signed by `other_key`,
    never the Library's; a hijacked `gpg.ssh.program` that always says "good"
    must not let it through."""
    _person_commit(repo, "typed, wrong key, GIT_CONFIG env override",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=other_key["priv"])
    fake_verifier = tmp_path / "fake-ssh-keygen.sh"
    fake_verifier.write_text(
        "#!/bin/bash\n"
        'echo \'Good "git" signature for convivy-library with ED25519 key '
        "SHA256:fake trusted fully'\n"
        "exit 0\n")
    fake_verifier.chmod(0o755)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "gpg.ssh.program")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(fake_verifier))
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert [c["subject"] for c in res["unsigned"]] == [
        "typed, wrong key, GIT_CONFIG env override"], (
        "a GIT_CONFIG_* environment override must not let an unapproved key verify")


@requires_ssh_signing
def test_verify_person_commit_pins_gpg_ssh_revocation_file_against_a_hijacked_local_config(
        repo, library_key):
    """`gpg.ssh.revocationFile` is read from the knowledge checkout's own
    `.git/config`, writable by any process running as the operator. A value
    there naming a file that lists the Library's own real key makes
    `ssh-keygen` report that key revoked, turning a genuinely Library-signed
    commit's signature from verified to unverified — a good signature
    misread as bad, which pages the operator with a false "bypass" every
    week (reviewer + security-reviewer, PR 1157 round 4). `_verify_person_
    commit` must pin this key too, or a repo-config value decides the
    outcome instead of a real signature check."""
    _person_commit(repo, "a Library-signed save, revocation file hijacked",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    revocation_file = repo / "fake-revocation-list"
    revocation_file.write_text(library_key["priv"].with_suffix(".pub").read_text())
    _git(repo, "config", "gpg.ssh.revocationFile", str(revocation_file))
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res["unsigned"] == [], (
        "a repo-config gpg.ssh.revocationFile must not turn a genuine Library "
        "signature into a false bypass")


@requires_ssh_signing
def test_verify_person_commit_pins_gpg_min_trust_level_against_a_hijacked_local_config(
        repo, library_key):
    """`gpg.minTrustLevel` is read from the same operator-writable
    `.git/config`. `gpg.ssh.allowedSignersFile` grants at most `fully`
    trust (git-config(1)); a repo-config value raising the required level
    past that (`ultimate`) makes a genuinely Library-signed commit's
    signature read as unverified — the same false-"bypass" failure as the
    `gpg.ssh.revocationFile` case above, through a different key (reviewer
    + security-reviewer, PR 1157 round 4)."""
    _person_commit(repo, "a Library-signed save, min trust level hijacked",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    _git(repo, "config", "gpg.minTrustLevel", "ultimate")
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res["unsigned"] == [], (
        "a repo-config gpg.minTrustLevel must not turn a genuine Library "
        "signature into a false bypass")


@requires_ssh_signing
def test_a_replace_ref_cannot_swap_a_forged_person_commit_for_a_genuine_one(
        repo, library_key):
    """`refs/replace/<sha>` is a local-only rewrite: every git command that
    reads a given sha — `log`, `show`, `verify-commit` alike — reads
    whichever commit the replace ref names instead, transparently, unless
    replacement is disabled. A process running as the operator can write one
    in the knowledge checkout's own `.git/refs/replace/`, pointing a forged,
    unsigned `KB-Person:` commit's sha at any commit the Library genuinely
    signed anywhere in history (it need not be a person commit itself) — the
    forged commit's own real subject, files and signature are then never
    read at all. Confirmed by hand: without `GIT_NO_REPLACE_OBJECTS`,
    `verify-commit` on the forged sha reports the GENUINE commit's good
    signature (platform/decisions/0104; reviewer + security-reviewer, PR
    1157 round 5)."""
    _person_commit(repo, "forged save", PERSON.replace("{person}", "person@example.test"))
    forged_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # A commit the Library genuinely signed, built on a side branch so
    # main's tip stays at the forged commit above, then the branch is
    # dropped — its object stays in the store with no ref reaching it,
    # exactly as a real `refs/replace` target would.
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _person_commit(repo, "a genuine Library-signed save",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    genuine_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-q", "-D", "side")

    _git(repo, "replace", forged_sha, genuine_sha)

    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    forged = next(c for c in res["commits"] if c["full_sha"] == forged_sha)
    assert forged["subject"] == "forged save", (
        "a refs/replace entry must not make this sha read as a different "
        "commit's subject")
    assert forged["path"] == "unsigned", (
        "a refs/replace entry must not let a forged, unsigned KB-Person "
        "commit read as the genuine commit it points at")


@requires_ssh_signing
@requires_grafts
def test_a_grafts_entry_cannot_hide_a_forged_person_commit_from_the_walk(
        repo, library_key):
    """`.git/info/grafts` overrides a commit's recorded PARENT for every git
    command that reads it, unless `GIT_GRAFT_FILE` disables it — deprecated
    but still honoured by this platform's git (see `_grafts_are_honoured`
    above); neither `--no-replace-objects` nor `-c core.graftFile=/dev/null`
    neutralises it, only `GIT_GRAFT_FILE` does, the same finding
    `kb_merge.py`'s `_git` already acted on. A process running as the
    operator can write a grafts line overriding the knowledge checkout's own
    main tip to skip straight over a forged, unsigned `KB-Person:` commit to
    its real grandparent — `audit()`'s first-parent `log` walk would then
    never enumerate the forged commit at all, so it is not misclassified, it
    is simply never read (platform/decisions/0104; reviewer +
    security-reviewer, PR 1157 round 5)."""
    _person_commit(repo, "forged save, grafted away",
                   PERSON.replace("{person}", "person@example.test"))
    forged_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    seed_sha = _git(repo, "rev-parse", "HEAD~1").stdout.strip()
    _commit(repo, "legit next write", TRAILER, prov="generated", holder="run-legit")
    tip_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    (repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "info" / "grafts").write_text(f"{tip_sha} {seed_sha}\n")

    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    forged = next((c for c in res["commits"] if c["full_sha"] == forged_sha), None)
    assert forged is not None, (
        "a .git/info/grafts entry must not make the first-parent walk skip "
        "over a forged KB-Person commit entirely")
    assert forged["path"] == "unsigned"


@requires_ssh_signing
def test_a_library_signed_person_commit_is_still_accepted_with_no_replacement(
        repo, library_key):
    """Regression check for the `GIT_NO_REPLACE_OBJECTS`/`GIT_GRAFT_FILE`
    pins above: an ordinary Library-signed commit, with no `refs/replace`
    or `.git/info/grafts` entry anywhere near it, must still be accepted —
    the two new environment pins must close the forgery gap without
    breaking the plain, unmanipulated path every earlier round depends on."""
    _person_commit(repo, "a plain Library-signed save",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res["unsigned"] == []
    assert res["not_isolated"] == []
    assert res["person_unjudged"] is None


# --- the local checkout's own object store is not trusted either (round 6) --
#
# Neither of the two tests below needs a replace ref or a grafts entry: both
# rewrite `.git` by a mechanism `GIT_NO_REPLACE_OBJECTS`/`GIT_GRAFT_FILE`
# does not touch at all (module docstring, "NEITHER A REPLACE REF NOR A
# GRAFT IS EVEN NEEDED").


@requires_ssh_signing
def test_a_substituted_loose_object_cannot_swap_a_forged_person_commit_for_a_genuine_one(
        repo, library_key):
    """A loose object is addressed by the path its own sha spells out, and no
    ordinary git read checks that the bytes stored there actually hash to
    that path. Overwriting the object file named by a forged, unsigned
    `KB-Person:` commit's own sha with a genuinely Library-signed commit's
    bytes must not let the forged commit read as judged, let alone clean —
    `_repo_integrity_problem`'s `git fsck --full` must catch the mismatch
    before a single commit is classified (reviewer, PR 1157 round 6)."""
    _person_commit(repo, "forged save, loose object substituted",
                   PERSON.replace("{person}", "person@example.test"))
    forged_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # A commit the Library genuinely signed, built on a side branch so main's
    # tip stays at the forged commit above — same shape as the replace-ref
    # test, just read a different way below.
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _person_commit(repo, "a genuine Library-signed save",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    genuine_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-q", "-D", "side")

    forged_path = repo / ".git" / "objects" / forged_sha[:2] / forged_sha[2:]
    genuine_path = repo / ".git" / "objects" / genuine_sha[:2] / genuine_sha[2:]
    forged_path.chmod(0o644)  # loose objects are mode 0444; cp onto it needs +w first
    forged_path.write_bytes(genuine_path.read_bytes())

    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res.get("error"), (
        "a loose object substituted under a forged commit's own sha must make "
        "the audit unjudged, never read as accepted")


def test_a_shallow_marker_cannot_hide_a_forged_person_commit_from_the_walk(repo):
    """`.git/shallow` names a commit as the boundary of history; every
    traversal, not only a real shallow clone, then treats that commit as
    having no parents at all — hiding a forged, unsigned `KB-Person:`
    commit beneath it from `audit()`'s first-parent walk, the same effect as
    the grafts attack but through a mechanism `GIT_GRAFT_FILE` does not
    affect (reviewer, PR 1157 round 6)."""
    _person_commit(repo, "forged save, hidden by a shallow marker",
                   PERSON.replace("{person}", "person@example.test"))
    _commit(repo, "legit next write", TRAILER, prov="generated", holder="run-legit")
    tip_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    (repo / ".git" / "shallow").write_text(f"{tip_sha}\n")

    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    assert res.get("error"), (
        "a .git/shallow entry that can hide a commit from the first-parent "
        "walk must make the audit unjudged, never read as clean")


@requires_ssh_signing
def test_the_integrity_guard_still_accepts_a_genuine_signed_commit_in_an_untampered_repo(
        repo, library_key):
    """Non-regression check for the two tests above: `_repo_integrity_problem`
    must find nothing wrong with a plain, unmanipulated checkout, or every
    real audit run would read as unjudged rather than clean."""
    _person_commit(repo, "a plain Library-signed save, nothing tampered",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))
    assert res.get("error") is None
    assert res["unsigned"] == []
    assert res["not_isolated"] == []
    assert res["person_unjudged"] is None


# --- `log`/`show` must read the same repository `_repo_integrity_problem`
# judged, not whatever this process's own environment points at (round 7) --
#
# `_repo_integrity_problem`'s `fsck --full` always runs under
# `_VERIFY_COMMIT_ENV`, scoped to `root`. Through round 6, `audit()`'s own
# `log`/`show` calls instead ran under this process's own inherited
# environment (plus the two no-replace overrides) — so an environment
# variable set for the weekly job (`launchctl setenv`, no root needed) could
# make them read a different repository or object store than the one the
# integrity guard had just certified clean.


def test_an_inherited_git_dir_cannot_redirect_log_and_show_to_a_different_repository(
        repo, tmp_path, monkeypatch):
    """`GIT_DIR`, confirmed by hand, overrides `git -C <path>`'s own
    repository choice outright for any call that does not pin an
    environment built from nothing: `git -C <real-repo> log ...` under an
    inherited `GIT_DIR` pointed elsewhere reads the OTHER repository, not
    the one `-C` named. A process running as the operator can set it for
    the weekly job's environment the same way the module docstring's
    `DEVELOPER_DIR` finding already relies on, pointing it at a wholly
    separate repository carrying a commit built to the forged commit's own
    sha — the same raw-loose-object placement `fsck --full` is built to
    catch (round 6), just relocated outside `root` entirely, where
    `_repo_integrity_problem` never looks. (`GIT_OBJECT_DIRECTORY` and
    `GIT_ALTERNATE_OBJECT_DIRECTORIES`, the two variables security-reviewer
    named for this same finding, were tried by hand in the same shape — a
    loose object shadowing a correct loose or packed primary, and an empty
    primary pointed at a fully populated external directory — and none of
    those reproduced it: both variables are consulted only when the
    primary lookup itself comes up empty, which `_repo_integrity_problem`'s
    own "missing object" failure already catches regardless of this round,
    so no test for them is included here; `_VERIFY_COMMIT_ENV` still
    excludes both, as defense in depth.)"""
    _person_commit(repo, "forged save, GIT_DIR redirected",
                   PERSON.replace("{person}", "person@example.test"))
    forged_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # A decoy repository the operator-level attacker fully controls,
    # entirely separate from `repo`'s own `.git` — `_repo_integrity_
    # problem`'s calls never target this path; only a `log`/`show` call
    # that inherits this process's own environment would. Built as a copy
    # of `repo` so every ancestor the walk needs is already present, then
    # the forged commit's own loose object is overwritten in the COPY with
    # a commit built elsewhere, mirroring round 6's technique but relocated
    # outside `repo` rather than applied to `repo`'s own store.
    decoy = tmp_path / "decoy"
    shutil.copytree(repo / ".git", decoy / ".git")
    _git(decoy, "checkout", "-q", "-b", "fabricated")
    (decoy / _path_for("a fabricated commit")).parent.mkdir(parents=True, exist_ok=True)
    (decoy / _path_for("a fabricated commit")).write_text("a fabricated commit")
    _git(decoy, "add", "-A")
    _git(decoy, "commit", "--quiet", "-m", "a fabricated commit")
    fabricated_sha = _git(decoy, "rev-parse", "HEAD").stdout.strip()

    forged_path = decoy / ".git" / "objects" / forged_sha[:2] / forged_sha[2:]
    fabricated_path = decoy / ".git" / "objects" / fabricated_sha[:2] / fabricated_sha[2:]
    forged_path.chmod(0o644)  # loose objects are mode 0444; overwriting needs +w first
    forged_path.write_bytes(fabricated_path.read_bytes())

    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    res = kb_audit.audit(since="30.days", ref="main", root=repo)
    forged = next(c for c in res["commits"] if c["full_sha"] == forged_sha)
    assert forged["subject"] == "forged save, GIT_DIR redirected", (
        "an inherited GIT_DIR must not make log/show read a different "
        "repository's commit as this sha's own")
    assert forged["path"] == "unsigned", (
        "an inherited GIT_DIR must not let a forged, unsigned KB-Person "
        "commit read as whatever commit the redirected repository substituted")


@requires_ssh_signing
def test_a_git_ahead_on_path_is_never_run_by_log_or_show(
        repo, tmp_path, monkeypatch, library_key):
    """Round 7 made `log`/`show` default to `git_bin=GIT`, the same pin
    `_verify_person_commit`'s `verify-commit` call already carried through
    `test_verify_person_commit_pins_git_by_absolute_path_against_a_hijacked_
    path` above, but nothing exercised it for `log`/`show` themselves: a
    later change back to a bare `"git"` there would pass every existing
    test, since `_verify_person_commit` and `_repo_integrity_problem` were
    already pinned before round 7 and so could not catch a regression
    scoped to just these two calls. The fake `git` below never forwards to
    the real binary and exits non-zero, so if `log` or `show` resolved it
    through `PATH` the walk would fail outright; it must never run at all,
    and the KB-Person commit below must still be read and judged clean."""
    _person_commit(repo, "a plain Library-signed save, nothing tampered",
                   PERSON.replace("{person}", "person@example.test"),
                   key_path=library_key["priv"])
    marker = tmp_path / "fake-git-ran"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/bash\n"
        f"echo ran >> {marker}\n"
        "exit 1\n")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (library_key["line"], None))

    assert not marker.exists(), (
        "log/show must resolve git by the pinned absolute path, never a "
        "git placed ahead of it on PATH")
    assert res.get("error") is None
    assert res["unsigned"] == []
    assert res["person_unjudged"] is None


def test_a_missing_ssh_keygen_binary_is_unjudged_and_not_clean(repo, tmp_path, monkeypatch):
    """Never a `PATH` fallback when the pinned absolute path itself turns out
    to be missing or not executable: every pending `KB-Person:` commit must
    read the same way a signer-route failure does — not cleared, not a
    proven forgery, never clean — and the signer route must not even be
    read, since nothing could verify against it anyway. `SSH_KEYGEN` has no
    role outside signature verification, so this stays scoped to the
    `KB-Person:` commits actually pending, unlike `GIT` below."""
    def _must_not_fetch():
        raise AssertionError("fetch_signer must not run when the verifier binary is missing")
    _person_commit(repo, "typed", PERSON.replace("{person}", "person@example.test"))
    monkeypatch.setattr(kb_audit, "SSH_KEYGEN", str(tmp_path / "no-such-binary"))
    res = kb_audit.audit(since="30.days", ref="main", root=repo, fetch_signer=_must_not_fetch)
    assert res["unsigned"], "a missing verifier binary must not read as a clean window"
    assert res["unsigned"][0]["unjudged"] is True
    assert "missing or not executable" in res["unsigned"][0]["why"]
    assert res["person_unjudged"]["count"] == 1


def test_a_missing_git_binary_makes_the_whole_audit_unjudged_not_just_person_commits(
        repo, tmp_path, monkeypatch):
    """`_repo_integrity_problem` needs `GIT` to run `rev-parse`/`fsck --full`
    before a single commit is read, so a missing or non-executable `GIT`
    must make the ENTIRE audit unjudged, not only its `KB-Person:` commits —
    the same generalisation the loose-object and shallow-marker guards make
    (reviewer, PR 1157 round 6). The signer route must not even be read,
    since `audit` returns before building a commit list at all."""
    def _must_not_fetch():
        raise AssertionError("fetch_signer must not run when the verifier binary is missing")
    _person_commit(repo, "typed", PERSON.replace("{person}", "person@example.test"))
    monkeypatch.setattr(kb_audit, "GIT", str(tmp_path / "no-such-binary"))
    res = kb_audit.audit(since="30.days", ref="main", root=repo, fetch_signer=_must_not_fetch)
    assert res.get("error"), "a missing GIT binary must not read as a clean window"
    assert "missing or not executable" in res["error"]


@pytest.mark.parametrize("reason", [
    "the credential at /tmp/fake/no-such-token is unreadable (FileNotFoundError)",
    "the Library answered HTTP 503 for /reference/person-saves/signer",
    "the Library's answer at /reference/person-saves/signer was not a JSON object",
])
def test_each_signer_route_failure_is_unjudged_and_not_clean(repo, reason):
    """Every one of the three failure shapes `fetch_signer_line` reports — no
    credential, a non-200 answer, a malformed body — must read the same way
    downstream: not cleared, not a proven forgery, and never clean. Needs no
    real signing key: the commit is never actually verified."""
    _person_commit(repo, "typed", PERSON.replace("{person}", "person@example.test"))
    res = kb_audit.audit(since="30.days", ref="main", root=repo,
                        fetch_signer=lambda: (None, reason))
    assert res["unsigned"], "a signer-route failure must not read as a clean window"
    assert res["unsigned"][0]["unjudged"] is True
    assert reason in res["unsigned"][0]["why"]
    assert res["person_unjudged"] == {"count": 1, "reason": reason}
    text = kb_audit.render(res)
    assert "COULD NOT JUDGE PERSON COMMITS" in text
    assert "UNVERIFIED" in text


def test_unjudged_person_commits_exit_3_not_clean(agentctl, repo, monkeypatch):
    """The same not-clean outcome, read the way the scheduled job reads it:
    through `agentctl kb audit`'s own exit code, which `bin/launch-weekly-kb-
    audit` treats as clean only at 0 (see that script's own exit-code table)."""
    from argparse import Namespace
    monkeypatch.setattr(agentctl, "KNOWLEDGE_ROOT", repo)
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", repo / "no-such-token")
    _person_commit(repo, "typed", PERSON.replace("{person}", "person@example.test"))
    assert agentctl.cmd_kb_audit(Namespace(since="30.days", ref="main", json=False)) == 3


# --- `fetch_signer_line` itself (library-protocol §2.2) ----------------------
#
# The real, network-facing function `audit` calls by default. Exercised here
# against a fake signer route (a stubbed `urlopen`) and a fixture credential
# file — never the real Library.

class _FakeSignerResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_signer_line_with_no_credential_file_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", tmp_path / "missing-token")
    line, reason = kb_audit.fetch_signer_line()
    assert line is None and reason


def test_fetch_signer_line_with_an_empty_credential_file_is_unreadable(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("   \n")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)
    line, reason = kb_audit.fetch_signer_line()
    assert line is None and reason


def test_fetch_signer_line_on_a_non_200_answer_is_unreadable(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("secret")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)

    monkeypatch.setattr(kb_audit.urllib.request, "urlopen", fake_urlopen)
    line, reason = kb_audit.fetch_signer_line()
    assert line is None
    assert "503" in reason


def test_fetch_signer_line_on_a_malformed_body_is_unreadable(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("secret")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)
    monkeypatch.setattr(kb_audit.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeSignerResponse(200, b"not json"))
    line, reason = kb_audit.fetch_signer_line()
    assert line is None and reason


def test_fetch_signer_line_rejects_a_body_with_no_allowed_signers_key(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("secret")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)
    monkeypatch.setattr(kb_audit.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeSignerResponse(200, b"{}"))
    line, reason = kb_audit.fetch_signer_line()
    assert line is None and reason


def test_fetch_signer_line_rejects_a_line_with_the_wrong_principal(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("secret")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)
    body = json.dumps({"allowed_signers": 'someone-else namespaces="git" ssh-ed25519 AAAA'})
    monkeypatch.setattr(kb_audit.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeSignerResponse(200, body.encode()))
    line, reason = kb_audit.fetch_signer_line()
    assert line is None and reason


def test_fetch_signer_line_accepts_a_valid_line(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("secret")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)
    good_line = 'convivy-library namespaces="git" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA'
    body = json.dumps({"allowed_signers": good_line})
    monkeypatch.setattr(kb_audit.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeSignerResponse(200, body.encode()))
    line, reason = kb_audit.fetch_signer_line()
    assert line == good_line and reason is None


def test_fetch_signer_line_uses_the_fixed_address_not_library_base_url(tmp_path, monkeypatch):
    """`LIBRARY_BASE_URL` repoints every ordinary Library read
    (`vault_plane.library_url`) and is readable AND settable by the same
    operator-account process that runs the audit. The signer line decides
    whether a `KB-Person:` commit's signature is accepted, so it must come
    from `vault_plane.fixed_library_url`, which ignores that variable — the
    same read `bin/agentctl`'s `_library_get` makes for the same reason
    (platform/decisions/0104, reviewer + security-reviewer, PR 1157 round 1).
    `monkeypatch.setattr` on the module constant stands in for the variable
    having been set before this process started, the same way
    `tests/test_vault_plane.py`'s own fixtures do."""
    token = tmp_path / "token"
    token.write_text("secret")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)
    monkeypatch.setattr(kb_audit.vault_plane, "LIBRARY_BASE_URL",
                        "http://attacker.example:9999")
    good_line = 'convivy-library namespaces="git" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA'
    body = json.dumps({"allowed_signers": good_line})
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        return _FakeSignerResponse(200, body.encode())

    monkeypatch.setattr(kb_audit.urllib.request, "urlopen", fake_urlopen)
    line, reason = kb_audit.fetch_signer_line()
    assert line == good_line and reason is None
    assert seen["url"] == kb_audit.vault_plane.fixed_library_url(kb_audit.SIGNER_PATH)
    assert "attacker.example" not in seen["url"]


@pytest.mark.parametrize("bad_line", [
    pytest.param(
        f'{kb_audit._SIGNER_LINE_PREFIX}AAAA\n'
        f'{kb_audit._SIGNER_LINE_PREFIX}CCCC',
        id="embedded-newline-second-signer-line"),
    pytest.param(f'{kb_audit._SIGNER_LINE_PREFIX}AAAA\r', id="trailing-carriage-return"),
    pytest.param(f'{kb_audit._SIGNER_LINE_PREFIX}AAAA cert-authority', id="extra-option"),
    pytest.param(
        f'{kb_audit._SIGNER_LINE_PREFIX}AAAA\n'
        'another-principal namespaces="git" ssh-ed25519 DDDD',
        id="second-principal"),
    pytest.param(f'{kb_audit._SIGNER_LINE_PREFIX}AAA$$$', id="non-base64-key"),
])
def test_fetch_signer_line_rejects_anything_but_exactly_one_well_formed_line(
        tmp_path, monkeypatch, bad_line):
    """Each of these still starts with `_SIGNER_LINE_PREFIX`, so the old
    prefix-only check (`str.startswith`) accepted every one of them and would
    have written the value verbatim into the allowed-signers file git trusts
    — admitting a second principal or key (reviewer + security-reviewer, PR
    1157 round 1). Only a value matching the line in full, with nothing
    before or after the base64 key, may pass."""
    token = tmp_path / "token"
    token.write_text("secret")
    monkeypatch.setattr(kb_audit.signal_client, "TOKEN_FILE", token)
    body = json.dumps({"allowed_signers": bad_line})
    monkeypatch.setattr(kb_audit.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeSignerResponse(200, body.encode()))
    line, reason = kb_audit.fetch_signer_line()
    assert line is None
    assert reason


# --- the report --------------------------------------------------------------


def test_the_report_leads_with_the_thing_needing_action(repo):
    _commit(repo, "a bypass", "nothing")
    _commit(repo, "attested one", TRAILER, prov="in-session")
    text = kb_audit.render(kb_audit.audit(since="30.days", ref="main", root=repo))

    assert text.index("BYPASSED") < text.index("WRITTEN ON ATTESTATION")
    assert "a bypass" in text
    # The report names why the existing guard does not catch these, because the
    # obvious reaction is "doesn't ARCH-395 stop that?" — and it does not.
    assert "not pushing TO it" in text


def test_bypasses_exit_3_not_2(agentctl, repo, monkeypatch, capsys):
    """3, because argparse already owns 2 for a usage error.

    The first live run proved why: the deployed binary had no `kb audit`
    subcommand yet, argparse exited 2, and the launcher read that as BYPASSES
    FOUND and logged a security finding for a command that never ran. An audit
    that manufactures a finding out of its own failure is worse than one that
    does not run.
    """
    from argparse import Namespace
    monkeypatch.setattr(agentctl, "KNOWLEDGE_ROOT", repo)

    _commit(repo, "a bypass", "unsigned")
    assert agentctl.cmd_kb_audit(Namespace(since="30.days", ref="main", json=False)) == 3

    # And a clean window is 0, so the non-zero genuinely means something.
    _git(repo, "reset", "--hard", "--quiet", "HEAD~1")
    _commit(repo, "cage write", TRAILER, prov="generated")
    assert agentctl.cmd_kb_audit(Namespace(since="30.days", ref="main", json=False)) == 0


def test_a_clean_window_says_so_rather_than_printing_nothing(repo):
    _commit(repo, "cage write", TRAILER, prov="generated")
    text = kb_audit.render(kb_audit.audit(since="30.days", ref="main", root=repo))
    assert "WRITTEN ON ATTESTATION (0) — nothing to review." in text
    assert "BYPASSED" not in text


# --- who could write ----------------------------------------------------
#
# `audit_access` never touches the network itself — `get` is injected, so
# these tests stub GitHub's responses and make no network call of their own
# (the task's own gate). `FakeGitHub` models exactly the recorded-baseline
# state from issue_01KZQA9FK7F6GZS4E4NCQRH0YB's comments 298 and 307 (the
# real org/repo those comments verified), against a made-up org/repo pair —
# `audit_access` takes both as required arguments, so nothing here needs the
# real names to pin the mechanism. The "everything matches" test is the
# control every drift test perturbs by exactly one fact.

_CLEAN_WORKFLOW_YAML = "name: ci\non: [push]\njobs:\n  build:\n    runs-on: ubuntu-latest\n"
AUDIT_ORG = "acme"
AUDIT_REPO = "acme/vault"


class FakeGitHub:
    """A `get(path) -> (code, payload)` stand-in for `github_app.request`,
    seeded at the recorded-baseline state. Each drift test mutates exactly one
    field before calling `audit_access`."""

    def __init__(self):
        self.collaborators = [{"login": "operator-login", "role_name": "admin"}]
        self.teams = []
        self.workflow_permissions = {"default_workflow_permissions": "read",
                                      "can_approve_pull_request_reviews": False}
        self.default_branch = "main"
        self.workflow_files = {"ci.yml": _CLEAN_WORKFLOW_YAML}
        self.installations = [
            {"app_slug": "render", "id": 1, "repository_selection": "all",
             "permissions": {"contents": "read", "workflows": "write"},
             "suspended_at": None},
            {"app_slug": "claude-design-import", "id": 2, "repository_selection": "all",
             "permissions": {"contents": "read"}, "suspended_at": None},
            {"app_slug": "cloudflare-workers-and-pages", "id": 3,
             "repository_selection": "selected", "permissions": {"contents": "write"},
             "suspended_at": None},
            {"app_slug": "claude", "id": 4, "repository_selection": "all",
             "permissions": {"contents": "write"}, "suspended_at": "2026-08-11T14:54:35Z"},
        ]
        # Non-200 overrides: path prefix -> (code, payload), checked before the
        # normal routing below, so a test can simulate a surface GitHub refused.
        self.overrides: dict[str, tuple[int, object]] = {}

    def get(self, path: str):
        for prefix, response in self.overrides.items():
            if path.startswith(prefix):
                return response
        if path == f"/repos/{AUDIT_REPO}/collaborators":
            return 200, self.collaborators
        if path == f"/repos/{AUDIT_REPO}/teams":
            return 200, self.teams
        if path == f"/repos/{AUDIT_REPO}/actions/permissions/workflow":
            return 200, self.workflow_permissions
        if path == f"/repos/{AUDIT_REPO}":
            return 200, {"default_branch": self.default_branch}
        if path == f"/repos/{AUDIT_REPO}/contents/.github/workflows?ref={self.default_branch}":
            return 200, [{"name": name} for name in self.workflow_files]
        if path.startswith(f"/repos/{AUDIT_REPO}/contents/.github/workflows/"):
            name = path.split("/workflows/", 1)[1].split("?", 1)[0]
            content = self.workflow_files.get(name)
            if content is None:
                return 404, {"message": "Not Found"}
            return 200, {"content": base64.b64encode(content.encode()).decode()}
        if path == f"/orgs/{AUDIT_ORG}/installations?per_page=100":
            return 200, {"total_count": len(self.installations), "installations": self.installations}
        raise AssertionError(f"FakeGitHub: unexpected path {path!r}")


def test_access_audit_passes_when_everything_matches_the_recorded_expectation():
    res = kb_audit.audit_access(FakeGitHub().get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert res["findings"] == []
    assert res["unreadable"] == []


def test_an_added_collaborator_is_reported():
    gh = FakeGitHub()
    gh.collaborators.append({"login": "someone-else", "role_name": "write"})
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any("collaborators" in f["surface"] for f in res["findings"])
    assert res["unreadable"] == []


def test_a_missing_github_login_reports_collaborators_unconfigured_not_clean(monkeypatch, tmp_path):
    cfg = tmp_path / "operator.json"
    cfg.write_text(json.dumps({"excluded_crews": [], "roster_crew": "x", "operator_marker": "x"}))
    monkeypatch.setenv("CONVIVY_OPERATOR_CONFIG", str(cfg))
    gh = FakeGitHub()
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any("collaborators" in u["surface"] for u in res["unreadable"])
    assert not any("collaborators" in f["surface"] for f in res["findings"])


def test_a_team_with_repository_access_is_reported():
    gh = FakeGitHub()
    gh.teams = [{"slug": "engineering"}]
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any(f["surface"] == "teams" and "engineering" in f["why"] for f in res["findings"])


@pytest.mark.parametrize("flip", [
    {"default_workflow_permissions": "write"},
    {"can_approve_pull_request_reviews": True},
])
def test_a_workflow_permission_flip_is_reported(flip):
    gh = FakeGitHub()
    gh.workflow_permissions.update(flip)
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any(f["surface"] == "workflow permissions" for f in res["findings"])


@pytest.mark.parametrize("yaml_text", [
    "name: ci\non: [push]\npermissions:\n  contents: write\njobs:\n  build:\n    runs-on: ubuntu-latest\n",
    "name: ci\non: [push]\npermissions: write-all\njobs:\n  build:\n    runs-on: ubuntu-latest\n",
    "name: ci\non: [push]\njobs:\n  build:\n    runs-on: ubuntu-latest\n    permissions:\n      contents: write\n",
])
def test_a_workflow_granting_contents_write_is_reported(yaml_text):
    gh = FakeGitHub()
    gh.workflow_files["ci.yml"] = yaml_text
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any(f["surface"] == "workflow files" and "ci.yml" in f["why"] for f in res["findings"])


def test_an_unparseable_workflow_files_multiline_yaml_error_renders_on_one_line():
    """`yaml.safe_load`'s own error text is multi-line by design (it quotes
    the offending snippet with a `^` marker on its own line) — real content
    from a workflow file in the audited repo, which only someone who already
    has write access to the audited repo could plant. Collapsed before
    `render_access` sees it, so the rendered report cannot be made to look
    like several lines of the audit's own output (security-reviewer, PR #803
    round 2)."""
    gh = FakeGitHub()
    gh.workflow_files["ci.yml"] = ("name: ci\non: [push]\njobs:\n  build:\n"
                                   "    runs-on: ubuntu-latest\n  bad: [unterminated")
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    hit = next(u for u in res["unreadable"] if u["surface"] == "workflow files")
    assert "\n" not in hit["why"]
    text = kb_audit.render_access(res)
    report_lines = text.splitlines()
    # The finding renders as exactly one of the report's lines, not several —
    # find it by its lead-in text and confirm nothing past it still belongs
    # to the same finding.
    matches = [i for i, line in enumerate(report_lines) if "could not parse ci.yml" in line]
    assert len(matches) == 1
    assert "while parsing" in report_lines[matches[0]]
    assert "expected" in report_lines[matches[0]]


def test_flatten_collapses_every_character_splitlines_treats_as_a_line_break():
    """`_flatten` has to match the boundary `str.splitlines()` uses, not a
    hand-picked list — that mismatch is exactly how `\\x1c`-`\\x1e` (File/Group
    Separator) survived round 2's fix into round 3 (reviewer and
    security-reviewer, PR #803 round 3). Generated from `splitlines()` itself
    rather than a list of characters, so the test can't share the same blind
    spot as the code it's checking."""
    boundary_chars = [chr(cp) for cp in range(0x3001)
                       if len(("a" + chr(cp) + "b").splitlines()) > 1]
    assert len(boundary_chars) >= 10  # sanity: the generator found the known set
    for ch in boundary_chars:
        flattened = kb_audit._flatten(f"line one{ch}line two")
        assert len(flattened.splitlines()) == 1, f"U+{ord(ch):04X} still splits _flatten's output"


def test_a_workflow_files_name_containing_a_line_separator_byte_renders_on_one_line():
    """Git allows any byte but NUL and `/` in a tree-entry name, so a workflow
    file's name is as much GitHub-sourced, attacker-influenced text as the
    YAML error text above — and `\\x1c` (File Separator) is one of the three
    bytes that rode through `_flatten` unflattened in round 3 because only the
    YAML-error vector had a regression test (security-reviewer, PR #803
    round 3)."""
    gh = FakeGitHub()
    del gh.workflow_files["ci.yml"]
    gh.workflow_files["evil\x1cfile.yml"] = ("name: ci\non: [push]\npermissions:\n"
                                              "  contents: write\njobs:\n  build:\n"
                                              "    runs-on: ubuntu-latest\n")
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    hit = next(f for f in res["findings"] if f["surface"] == "workflow files")
    assert len(hit["why"].splitlines()) == 1
    text = kb_audit.render_access(res)
    report_lines = text.splitlines()
    matches = [i for i, line in enumerate(report_lines) if "evil" in line and "file.yml" in line]
    assert len(matches) == 1


def test_a_workflow_granting_contents_read_is_not_reported():
    """The other half: a read-only or absent permissions block must not be
    flagged, or the report becomes noise nobody trusts (see the module
    docstring's "cries wolf" reasoning for the write-history half of this
    file)."""
    gh = FakeGitHub()
    gh.workflow_files["ci.yml"] = ("name: ci\non: [push]\npermissions:\n  contents: read\n"
                                   "jobs:\n  build:\n    runs-on: ubuntu-latest\n")
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert res["findings"] == []


def test_a_repo_with_no_workflows_directory_is_not_unreadable():
    gh = FakeGitHub()
    gh.overrides[f"/repos/{AUDIT_REPO}/contents/.github/workflows?ref={gh.default_branch}"] = \
        (404, {"message": "Not Found"})
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert res["unreadable"] == []
    assert res["findings"] == []


def test_a_new_installation_is_reported_whatever_its_permissions():
    gh = FakeGitHub()
    gh.installations.append({"app_slug": "acme-bot", "id": 99,
                             "repository_selection": "all",
                             "permissions": {"contents": "read"}, "suspended_at": None})
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any("new installation" in f["why"] and "acme-bot" in f["why"]
              for f in res["findings"])


def test_a_widened_installation_permission_is_reported():
    gh = FakeGitHub()
    render = next(i for i in gh.installations if i["app_slug"] == "render")
    render["permissions"]["contents"] = "write"
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any(f["surface"] == "installations" and "render" in f["why"]
              and "permissions.contents" in f["why"] for f in res["findings"])


def test_an_unsuspended_claude_is_reported_as_critical_and_sorts_first():
    gh = FakeGitHub()
    claude = next(i for i in gh.installations if i["app_slug"] == "claude")
    claude["suspended_at"] = None
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    hit = [f for f in res["findings"] if f["surface"] == "installations" and "claude" in f["why"]
          and "suspended" in f["why"]]
    assert hit and hit[0].get("critical") is True

    # Add an unrelated, non-critical drift too, so the ordering claim is real
    # rather than coincidental with only one finding present.
    gh.teams = [{"slug": "engineering"}]
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    text = kb_audit.render_access(res)
    assert text.index("UN-SUSPENDED") < text.index("teams:")


@pytest.mark.parametrize("surface,path", [
    ("collaborators", f"/repos/{AUDIT_REPO}/collaborators"),
    ("teams", f"/repos/{AUDIT_REPO}/teams"),
    ("workflow permissions", f"/repos/{AUDIT_REPO}/actions/permissions/workflow"),
    ("installations", f"/orgs/{AUDIT_ORG}/installations?per_page=100"),
])
def test_an_unreadable_surface_is_reported_not_passed(surface, path):
    gh = FakeGitHub()
    gh.overrides[path] = (403, {"message": "Resource not accessible by integration"})
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert res["unreadable"] and res["unreadable"][0]["surface"] == surface
    # An unreadable surface must never also present as a clean (no-finding)
    # pass — `render_access` has to say so, not just the structured result.
    text = kb_audit.render_access(res)
    assert "COULD NOT READ" in text


def test_the_org_installations_endpoint_being_unreachable_is_exactly_what_this_jobs_app_sees_live():
    """Not a stub of a hypothetical: `GET /orgs/<org>/installations` with this
    job's own live installation token returns exactly this 403 today
    (verified 2026-10-07, against the real org/repo `main()` audits) — the App
    holds no organization-level permission. Pinning the real shape here,
    rather than a generic 403, keeps this test from silently drifting away
    from what the credential this job actually uses can and cannot read."""
    gh = FakeGitHub()
    gh.overrides[f"/orgs/{AUDIT_ORG}/installations?per_page=100"] = (
        403, {"message": "Resource not accessible by integration",
             "documentation_url": "https://docs.github.com/rest/orgs/orgs"
                                   "#list-app-installations-for-an-organization",
             "status": "403"})
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert res["unreadable"] == [{"surface": "installations",
                                  "why": f"GET /orgs/{AUDIT_ORG}/installations returned 403"}]


def test_a_truncated_installations_page_is_unreadable_not_silently_short():
    gh = FakeGitHub()
    gh.overrides[f"/orgs/{AUDIT_ORG}/installations?per_page=100"] = (
        200, {"total_count": 7, "installations": gh.installations})  # 4 real entries, claims 7
    res = kb_audit.audit_access(gh.get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any(u["surface"] == "installations" and "unread page" in u["why"]
              for u in res["unreadable"])


def test_render_access_says_everything_matched_when_nothing_is_wrong():
    text = kb_audit.render_access(kb_audit.audit_access(FakeGitHub().get, org=AUDIT_ORG, repo=AUDIT_REPO))
    assert "nothing to review" in text
    assert "COULD NOT READ" not in text
    assert "DRIFT" not in text


def test_a_network_error_on_one_surface_is_unreadable_not_a_crash():
    """`github_app.request` catches only `HTTPError`; a `URLError` (DNS
    failure, refused connection, timeout) used to escape `audit_access`
    uncaught and crash `main()` with Python's default exit 1 — a code the
    job's exit-code table does not reserve for this (reviewer, PR #803 round
    1). It must land in `unreadable` for the one surface that failed, exactly
    like a non-200 response, and leave every other surface's read unaffected."""
    gh = FakeGitHub()
    real_get = gh.get

    def flaky_get(path: str):
        if path == f"/repos/{AUDIT_REPO}/teams":
            raise urllib.error.URLError("Connection refused")
        return real_get(path)

    res = kb_audit.audit_access(flaky_get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any(u["surface"] == "teams" and "network error" in u["why"]
              for u in res["unreadable"])
    # The surface that raised is reported unreadable, not silently clean, and
    # every other surface still read normally.
    assert not any(f["surface"] == "teams" for f in res["findings"])
    assert not any(u["surface"] != "teams" for u in res["unreadable"])
    text = kb_audit.render_access(res)
    assert "COULD NOT READ" in text


def test_a_read_phase_timeout_on_one_surface_is_unreadable_not_a_crash():
    """`github_app.request`'s `try` wraps `urlopen` and `resp.read()`
    together, but a timeout that expires during `resp.read()` (the connection
    succeeds; the response is merely slow to finish arriving) raises a bare
    `TimeoutError`, not `urllib.error.URLError` — so the round-1 fix's
    `except urllib.error.URLError` left this trigger uncaught, crashing
    `main()` with Python's default exit 1 rather than landing in
    `unreadable` (security-reviewer, PR #803 round 2)."""
    gh = FakeGitHub()
    real_get = gh.get

    def flaky_get(path: str):
        if path == f"/repos/{AUDIT_REPO}/teams":
            raise TimeoutError("timed out")
        return real_get(path)

    res = kb_audit.audit_access(flaky_get, org=AUDIT_ORG, repo=AUDIT_REPO)
    assert any(u["surface"] == "teams" and "network error" in u["why"]
              for u in res["unreadable"])
    assert not any(f["surface"] == "teams" for f in res["findings"])
    assert not any(u["surface"] != "teams" for u in res["unreadable"])


def test_main_scopes_the_minted_token_to_knowledge_with_read_only_permissions(monkeypatch):
    """`kb_merge.py` already scopes this same App's token to the one repo it
    acts on (lib/agent-platform/kb_merge.py:666-668); `main()` minted its token
    with no `repositories=`, so it read with contents/metadata:read across
    every repository the org-wide installation can see rather than
    `convivy/knowledge` alone (reviewer + security-reviewer, PR #803 round 1).

    `github_app` is stubbed end to end — `app_jwt`, `installation_for_owner` and
    `installation_token` never run — so this never mints a real token or
    calls GitHub.
    """
    import github_app as GA

    monkeypatch.setattr(GA, "installed_app",
                        lambda: GA.InstalledApp(app_id="1234567", key_path=Path("/dev/null"),
                                                slug="test-app"))
    monkeypatch.setattr(GA, "key_problem", lambda *a, **k: None)
    monkeypatch.setattr(GA, "app_jwt", lambda *a, **k: "stub-jwt")
    monkeypatch.setattr(GA, "installation_for_owner", lambda *a, **k: {"id": 123})

    calls: dict = {}

    def fake_installation_token(jwt, installation_id, **kwargs):
        calls["kwargs"] = kwargs
        return "stub-token"

    monkeypatch.setattr(GA, "installation_token", fake_installation_token)
    monkeypatch.setattr(kb_audit, "audit_access",
                        lambda get, **k: {"findings": [], "unreadable": []})

    rc = kb_audit.main([])

    assert rc == 0
    assert calls["kwargs"]["repositories"] == ["knowledge"]
    assert calls["kwargs"]["permissions"] == {"contents": "read", "metadata": "read"}


def test_main_resolves_the_convivy_bosun_apps_own_installation_with_two_installed(monkeypatch):
    """The App's installation listing carries TWO installations (`convivy`
    and `convivybuilder`, once installed for homebrew-tap, PR #884) —
    `GA.single_installation`'s "exactly one installation total" count would
    refuse this with "count: the App has 2 installations, not exactly one"
    and `main()` would return 2. `GA.installation_for_owner` asks GitHub for
    `convivy`'s installation directly and never lists installations at all,
    so `main()` still reaches 0. `GA.request` is the real function; only the
    wire underneath it is faked, so this exercises the actual per-owner HTTP
    lookup, not a stand-in for it."""
    import github_app as GA

    monkeypatch.setattr(GA, "installed_app",
                        lambda: GA.InstalledApp(app_id="1234567", key_path=Path("/dev/null"),
                                                slug="test-app"))
    monkeypatch.setattr(GA, "key_problem", lambda *a, **k: None)
    monkeypatch.setattr(GA, "app_jwt", lambda *a, **k: "stub-jwt")
    monkeypatch.setattr(GA, "installation_token", lambda *a, **k: "stub-token")
    monkeypatch.setattr(kb_audit, "audit_access",
                        lambda get, **k: {"findings": [], "unreadable": []})
    seen = []

    def fake_request(method, url, bearer, body, opener=None):
        seen.append(url)
        if url.endswith("/app/installations?per_page=100"):
            return 200, [{"id": 1, "account": {"login": "convivy"}},
                        {"id": 2, "account": {"login": "convivybuilder"}}]
        if url.endswith("/orgs/convivy/installation"):
            return 200, {"id": 1, "account": {"login": "convivy"}}
        raise AssertionError(f"unexpected request to {url}")

    monkeypatch.setattr(GA, "request", fake_request)

    rc = kb_audit.main([])

    assert rc == 0, "resolving convivy's own installation must succeed with two installed"
    assert any(u.endswith("/orgs/convivy/installation") for u in seen)
    assert not any("/app/installations" in u for u in seen), (
        "installation_for_owner must never list installations to find its own")
