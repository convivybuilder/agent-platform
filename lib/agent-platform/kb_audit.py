"""Read the KB's write history back — the compensating control for `in-session`.

ARCH-408 grants `in-session` a direct write to knowledge/main. It rests on the
writing agent's own attestation that the operator agreed to the change — unverifiable at
write time, and accepted on the condition that the writes get read back in
batch. This is that read-back. Without it the provenance has detection in
principle and nobody looking in practice.

Two other provenances once wrote directly too: `verifier-pass`, on a
kb-sync-verifier PASS, and `generated`, on a path allowlist. `generated` came
off the direct path in platform/decisions/0081 (2026-09-13), alongside `keel`
and `steward`. `verifier-pass` took two separate changes to close, not one:
0081 removed `kb apply --provenance verifier-pass`, but `scribe apply
--verifier-run` was a SECOND, separate direct-write path — this module's
read-back does not gate it through `kb_writes.policy_for` at all, since it
never called that function. It made 14 verifier-backed writes between
2026-08-01 and 2026-08-19, then sat unused but still live and callable straight
through 0081 landing on 2026-09-13, until this cage's own round-2 revision
refused it at the input on 2026-09-14. As of that revision `verifier-pass` is
off both direct-write paths, `kb apply` and `scribe apply`. Commits already on
main under any of the four are read back here exactly as they were the day
they landed, judged by the policy in force when each was made rather than by
today's. `kb_writes.GENERATED_PATH_RE` stays live for that reason: this module
still uses it to check a historical `generated` claim against the paths that
provenance was ever allowed to touch.

It answers two questions over a window:

  1. WHAT WAS WRITTEN ON ATTESTATION — every `in-session` commit, so a human can
     skim what agents claimed he agreed to.
  2. WHAT ARRIVED BY NEITHER SANCTIONED PATH — the invariant is that every commit
     on main comes through the cage or as a PR merge. A commit that is neither is
     a bypass, and nothing else in the platform would notice it.

The second is the one that pays for the tool. On the first real run it found six
in a week: two from the briefing job before it was routed through the cage, and
four docs commits pushed straight to main from a branch — which the ARCH-395
pre-commit hook cannot catch, because it blocks committing ON main rather than
pushing TO it.

A `KB-Person:` CLAIM IS ITSELF VERIFIED, NOT JUST PRESENT. The fifth
corroboration check below only asks that a `person` claim carry the trailer;
anyone with push access could still write one by hand. platform/decisions/0104
closes that: the Library signs every person commit it builds with an SSH key
no agent can read, and `kb_audit` accepts `KB-Person:` only on a commit that
key signed (library-protocol §2.2). `audit` checks every such commit's
signature against `GET /reference/person-saves/signer` and folds a forged or
unverifiable one into the bypass list — see `fetch_signer_line` and
`_verify_person_commit`.

THE VERIFIER AND THE git THAT RUNS IT ARE BOTH PINNED BY ABSOLUTE PATH, NEVER
A BARE NAME. `_verify_person_commit` passes `-c gpg.ssh.program=...` to pin
WHICH CONFIG VALUE git reads, but a bare value is still resolved through
`PATH` the same way `execvp` does, and the weekly job's own
`launchd/com.convivy.weekly-kb-audit.plist` sets `PATH` to
`__HOME__/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin` —
the first two directories writable by any process running as the operator,
platform/decisions/0104's own threat model. A program named `ssh-keygen`
planted there would decide what `verify-commit` reports no matter which
value `-c` pins (reviewer + security-reviewer, PR 1157 round 2); a `git`
planted there would decide it regardless of `-c` at all, since `-c` is only
ever interpreted by whichever binary that name resolves to. `SSH_KEYGEN` and
`GIT` name the OS-shipped binary at `/usr/bin` instead — root-owned and
outside every directory a same-account process can write — the same
absolute-path pin `OPENSSL = "/usr/bin/openssl"` applies in `github_app.py`
against the identical PATH-resolution bug. `audit` treats either path
missing or not executable the same as the signer route being unreadable:
every pending `KB-Person:` commit goes to `person_unjudged`, never read as
clean.

PINNING THE PATH IS NOT THE END OF IT ON macOS: `/usr/bin/git` IS ITSELF A
DISPATCH STUB. The Command Line Tools ship it as a thin stub that hands off
to `xcrun git`, which runs whichever actual binary sits under the directory
the `DEVELOPER_DIR` environment variable names (confirmed by `otool -L
/usr/bin/git`, which links `libxcselect.dylib`, the dispatch library;
`/usr/bin/ssh-keygen` links no such library — it is the OS-shipped OpenSSH
binary, not a stub, and runs under whichever environment launched it). A
process running as the operator can set `DEVELOPER_DIR` for every launchd
job with `launchctl setenv`, no root needed — platform/decisions/0104's
threat model again — and a planted git under that directory would decide
`verify-commit`'s answer no matter which absolute path or `-c` flag this
call pins, since the stub never reaches the pinned binary at all (reviewer +
security-reviewer, PR 1157 round 3). Because git launches `ssh-keygen` as
its `gpg.ssh.program` child, a planted git controls what environment
`ssh-keygen` runs under too, so closing `DEVELOPER_DIR` for git closes the
only route it had into `ssh-keygen` as well. `xcode-select`'s own setting is
the same kind of redirection but needs root to change, so it stays out of
this threat model. Every other environment-mediated substitution is the
same shape: `GIT_CONFIG_PARAMETERS`/`GIT_CONFIG_COUNT`+`KEY`/`VALUE` can set
`gpg.ssh.program` without touching the repo's config file at all (command-
line `-c` still outranks it, confirmed by hand, but nothing here should rest
on one more precedence rule continuing to hold), and `GIT_SSH`/`GIT_DIR`/
`DYLD_*`/`LD_*` all read from the same environment. `_verify_person_commit`
closes the whole class at once rather than one variable at a time: the
`verify-commit` call runs under an environment BUILT FROM NOTHING, never
`os.environ` minus a deny-list, so none of these variables reach either
binary regardless of which one turns out to matter next.

A FORGED COMMIT CAN HIDE BEHIND A GENUINE ONE'S OBJECT, NOT JUST ITS CONFIG.
`refs/replace/<sha>` and `.git/info/grafts` are local-only rewrites: a
process running as the operator can write either, in the knowledge
checkout's own `.git` directory, naming a forged `KB-Person:` commit's sha
and pointing it at any commit anywhere in history the Library genuinely
signed. Every git command that reads that sha without disabling replacement
— `log`, `show`, `verify-commit` alike — then reads the GENUINE commit's
parents, tree and message instead of the forged one actually on `main`
under that sha: `log`'s subject/trailers, `show --name-only`'s changed
files, and `verify-commit`'s signature check all come back clean, and the
real, unreviewed commit is reported `attested`, never a bypass
(platform/decisions/0104; reviewer + security-reviewer, PR 1157 round 5).
Confirmed by hand on this platform's git (2.54.0): `--no-replace-objects`
neutralises `refs/replace`, but neither it nor `-c core.graftFile=/dev/null`
neutralises a `.git/info/grafts` entry, which needs `GIT_GRAFT_FILE`
instead — the same finding `kb_merge.py`'s `_git` already acted on.
`publish_scan.no_replace_env` forces both `GIT_NO_REPLACE_OBJECTS` and
`GIT_GRAFT_FILE`; `_VERIFY_COMMIT_ENV` is built from it, layered over a base
of nothing rather than this process's own inherited environment (round 7
below says why that distinction itself is load-bearing), and every git
invocation in this module that can affect a verdict — `_repo_integrity_
problem`'s two calls, `_verify_person_commit`'s, and `audit()`'s `log`/
`show` — runs under it.

NEITHER A REPLACE REF NOR A GRAFT IS EVEN NEEDED: A LOOSE OBJECT CAN BE
SUBSTITUTED UNDER ITS OWN NAME. A loose object is addressed by the path its
own sha spells out, and no ordinary git read (`log`, `show`, `verify-commit`
alike) checks that the bytes stored there actually hash to that path —
`lib/agent-platform/run_sandbox.py` documents this same finding, confirmed by
hand, for the identical git versions this module runs under. Deleting and
recreating the object file needs write permission only on its fanout
DIRECTORY, never on the object itself (loose objects are mode 0444), so a
process running as the operator can overwrite the file named by a forged,
unsigned `KB-Person:` commit's own sha with a genuinely Library-signed
commit's bytes, and every reader of that sha — including `verify-commit` —
reads the genuine commit instead. That reaches the same place `refs/replace`
and `.git/info/grafts` do, through a mechanism neither `GIT_NO_REPLACE_OBJECTS`
nor `GIT_GRAFT_FILE` touches (reviewer, PR 1157 round 6). Separately,
`.git/shallow` names a commit as the boundary of history: every traversal,
not only a real shallow clone, then treats that commit as having no parents
at all, which `GIT_GRAFT_FILE` does not affect since `.git/shallow` is read
from its own fixed path, not through the grafts mechanism (git's documented
shallow-boundary behaviour). A process running as the operator can name the
commit immediately after a forged one there, and `audit()`'s first-parent
walk would never enumerate the forged commit beneath it at all — not
misclassified, simply never read (reviewer, PR 1157 round 6).

Both are closed the same way, before a single commit is read, rather than
mechanism by mechanism as the five rounds before this one did:
`_repo_integrity_problem` refuses a shallow repository outright
(`git rev-parse --is-shallow-repository`) and runs `git fsck --full <rev>`,
scoped to the exact sha `audit()` is about to walk, which recomputes every
object reachable from it — loose or packed, including one reachable only
through `objects/info/alternates` — against the path or index entry it is
stored under and fails when they disagree. Confirmed by hand, on this
platform's git, for a substituted commit object, a substituted tree object,
and one reached only through an alternate; also confirmed that scoping to
`rev` is necessary, not cosmetic: `fsck` given no revision at all also
checks the connectivity of every ref in the repository, including ones this
audit never reads, and failed on nothing worse than a dangling
`origin/HEAD` symref left by an ordinary `fetch --prune` — a reason that
has nothing to do with this finding. A failure here makes `audit()` return
the SAME `error` result an unreadable ref already does, for every commit in
the range, not only `KB-Person:` ones: a hidden or substituted parent can
change what corroboration sees for any commit downstream of it, not only a
person commit's signature. Both calls run under `_VERIFY_COMMIT_ENV`,
pinned to `GIT`, for the reason `_verify_person_commit`'s own call does: a
hijacked `git` on `PATH` or a redirected `DEVELOPER_DIR` could otherwise
report this guard itself clean regardless of what is actually on disk.

JUDGING THE REAL STORE IS WORTHLESS IF THE NEXT READ USES A DIFFERENT ONE.
Through round 6, `log` and `show --name-only` — the calls that actually
produce the subject, trailers and changed-file list every classification
and corroboration check reads — ran under `publish_scan.no_replace_env()`
with no base, a copy of this process's own inherited environment.
`GIT_DIR`, confirmed by hand, overrides `-C <path>`'s own repository choice
outright: `git -C <real-repo>` under an inherited `GIT_DIR` pointed
elsewhere reads the OTHER repository, not the one `-C` named, for every
command that does not pin an environment built from nothing — settable for
the weekly job's environment with `launchctl setenv`, no root needed
(platform/decisions/0104's threat model again, the same mechanism this
docstring's `DEVELOPER_DIR` finding already relies on). A process running
as the operator could point it at a wholly separate repository carrying a
commit built to this sha's own path, the same raw-loose-object placement
`fsck --full` above is built to catch, just relocated outside `root`
entirely — and `_repo_integrity_problem`, which never targets anywhere but
`root`, would still report `root`'s REAL store clean while `log`/`show`,
redirected to the other repository, reported that commit's subject,
trailers and files as the real commit's own (security-reviewer, PR 1157
round 7): the guard and the read it was meant to cover were never looking
at the same repository, let alone the same object store. Checked by hand
and NOT found to reproduce this on their own, with `root`'s own primary
store left in place and correct: `GIT_OBJECT_DIRECTORY` and
`GIT_ALTERNATE_OBJECT_DIRECTORIES`, the two variables security-reviewer
named — across a loose object shadowing a loose primary, a loose object
shadowing a PACKED primary, and an entirely empty primary pointed at a
fully populated external directory, every one of these still read the
object genuinely stored in the discovered primary, never the redirected
one; both variables behave as a fallback consulted only when the primary
lookup itself comes up empty, which `_repo_integrity_problem`'s own
"missing object" failure already catches independently of this round (so
a test built on removing the object from `root`'s primary could not be
made to fail against the pre-round-7 code either, and is not included
here). `log` and `show` now run under `_VERIFY_COMMIT_ENV` regardless,
pinned to `GIT`, exactly like `_repo_integrity_problem`'s own two calls —
one environment, naming neither `GIT_DIR` nor either object-directory
variable, for every git invocation in this module whose output can affect
a verdict, closing the confirmed `GIT_DIR` vector and the unconfirmed
object-directory one alike. Confirmed by hand that `_VERIFY_COMMIT_ENV`'s
existing inputs (`PATH=/usr/bin:/bin`, `GIT_NO_REPLACE_OBJECTS`,
`GIT_GRAFT_FILE`) are already sufficient for both calls: neither needs
`HOME`, a locale variable, or anything else `_verify_person_commit`'s own
call does not already run without.

Checked by hand and found NOT to reach this guard: `fsck.skipList` (naming
the substituted sha), `receive.fsck.skipList`, `fetch.fsck.skipList` (not
even read by a bare `fsck`, only by `receive-pack`/`fetch-pack`), and a
`fsck.<msg-id>=ignore` entry for a plausible msg-id all leave "error: hash
mismatch" in place on a repository carrying a substituted loose object —
the hash-mismatch check runs before an object is far enough into `fsck`'s
parsing to be classified under any msg-id, so there is no message-id or
skip-list gate here for a repo-config value to open (security-reviewer, PR
1157 round 7, non-blocking). No `-c` pin was added to the `fsck --full`
call for this reason: there is nothing confirmed to pin against.

What this does not close: `objects/info/alternates` and `.git/packed-refs`
are not separate surfaces needing their own guard. An object reachable only
through an alternate is still an object `fsck --full` checks; packed-refs is
only a different on-disk FORMAT for a ref's value, and `git_refs.
origin_main_sha`'s `show-ref --verify --hash` already reads whichever format
holds the live one, with no separate "packed" code path to miss. The ref
`audit()` starts its walk from is the one thing this approach cannot close:
a process running as the operator can move `refs/remotes/origin/main` itself
back to an earlier, genuine commit, quietly shrinking the audited window,
and nothing here can tell that apart from main having genuinely not
advanced — only a fetch compared against what GitHub currently reports
would, and that is a network dependency this round does not add.

CLASSIFICATION IS DELIBERATELY GENEROUS ABOUT WHAT COUNTS AS SANCTIONED. The
legacy `scribe apply` cage predates the `KB-Write:` trailer and signs its commits
in prose; counting those as bypasses would have reported 33 false positives in
the first week and taught everyone to ignore the report. An audit that cries wolf
is worse than none, because it converts a real signal into noise someone learns
to skip.

`audit_access`/`render_access`, below, answer a DIFFERENT question from
`audit`/`render` above: not who wrote to `knowledge/main`, but who COULD —
collaborators, teams, the repo's default workflow-token permissions, any
workflow file granting itself `contents: write`, and every GitHub App installed
on the audited org (issue_01KZQA9FK7F6GZS4E4NCQRH0YB, split from the write-audit
issue because two of its controls were verified once on 2026-08-11 and nothing
has watched them since). The expected state is a literal snapshot from that
verification (comments 298 and 307 on the issue), not a live derivation — a
value here goes stale the moment the operator changes a setting on purpose, and the only
way to tell "changed on purpose" from "drifted" is a human reading the diff this
module reports, not a rule this module could apply on its own.

BRANCH PROTECTION IS DELIBERATELY LEFT OUT, pending issue_01KZQA8A1SEEWSNYV5H8N0EQW7.
Adding a half-built check for it here would be worse than the gap: a reader who
sees `audit_access` run and pass would reasonably assume branch protection was
covered.

INSTALLATION REPOSITORY SCOPE IS CHECKED BY FIELD, NOT BY ASKING GITHUB WHICH
REPOSITORIES A `selected` INSTALLATION ACTUALLY REACHES. Resolving that live
needs either that installation's own private key (this platform holds its own
App's, and the Library's, but not render's, Cloudflare's, or the CI-runner
App's) or a user access token issued through that specific App's own OAuth
flow — the operator's personal token is neither and was refused with
`GET /user/installations/{id}/repositories` → 403 (verified live, 2026-10-07).
So this checks `repository_selection` and `permissions` against the recorded
baseline and nothing more: a `selected` installation that is re-granted
the audited repo while its `repository_selection` field stays `"selected"`
would not be caught. That is a real gap in what this check can see, not a
guard this module could add — no credential exists yet to build the check
that would close it.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import yaml

import kb_writes
import builder_root as BR
import git_refs
import operator_config
import projects
import publish_scan
import signal_client
import vault_plane

KNOWLEDGE = BR.root() / "knowledge"

# --- who could write: expected state, verified live (issue_01KZQA9FK7F6GZS4E4NCQRH0YB,
# comments 298 and 307, 2026-08-11) ------------------------------------------


def _expected_collaborators() -> "frozenset[tuple[str, str]] | None":
    """The one collaborator GitHub should ever report on the audited repo:
    `(operator_config.get("github_login"), "admin")`. `None` when the operator
    config has no `github_login` — `audit_access` treats that as unreadable,
    never as a clean read, so a missing login is never mistaken for an
    actually-matching audit."""
    try:
        login = operator_config.get("github_login")
    except operator_config.OperatorConfigError:
        return None
    return frozenset({(login, "admin")})

# The audited repo's own default-workflow-token grant. `can_approve_pull_request_reviews`
# was flipped `true` -> `false` on 2026-08-11 in the same decision: it had let a
# workflow approve a pull request even without `contents: write`.
EXPECTED_WORKFLOW_PERMISSIONS = {
    "default_workflow_permissions": "read",
    "can_approve_pull_request_reviews": False,
}

# Every GitHub App installed on the audited org that can reach, or is recorded
# as NOT reaching, the audited repo — keyed by `app_slug`. `permissions` only
# carries the fields this checklist actually watches (`contents`, `workflows`);
# comparing GitHub's full permissions dict would flag every unrelated permission
# GitHub adds to an App over time as if it were a KB-relevant drift.
# `repository_selection` is omitted for `claude-design-import` because comment
# 307 never recorded it — this module asserts only what was actually verified.
EXPECTED_INSTALLATIONS = {
    "render": {"repository_selection": "all", "suspended": False,
               "permissions": {"contents": "read", "workflows": "write"}},
    "claude-design-import": {"suspended": False,
                             "permissions": {"contents": "read"}},
    # Does not reach the audited repo (verified 2026-08-11) — see the module
    # docstring's note on why that fact is not re-derived live every run.
    "cloudflare-workers-and-pages": {"repository_selection": "selected", "suspended": False,
                                     "permissions": {"contents": "write"}},
    "claude": {"repository_selection": "all", "suspended": True,
              "permissions": {"contents": "write"}},
}

# The machine-readable trailer the ARCH-408 cage writes. `holder` is the LAST
# field and captures the rest of the line rather than `\S+`: `kb_writes.valid_holder`
# now accepts a holder containing spaces (the Library's own checkout can hand
# agentctl an email or a display name), and the trailer records that holder
# unaltered. Nothing after it on the line, and `.` does not match the newline
# that would start a second trailer, so a holder containing one still cannot
# reach past this field.
TRAILER_RE = re.compile(
    r"^KB-Write:\s+(?P<verb>\S+)\s+(?P<ref>\S+)\s+(?P<provenance>\S+)\s+(?P<holder>.+)$",
    re.MULTILINE)

# The second line a `person` write carries, naming the email the cage verified.
# Only the cage can produce it, so a `person` claim without one is false on its face.
# Any line that starts like one is counted, well-formed or not, so a second line
# cannot hide behind a valid first. The value must be a conservative email shape
# spanning the whole line: it is printed into the report, so it may not carry ESC,
# other control or bidi characters.
PERSON_LINE_RE = re.compile(r"^KB-Person:[^\n]*$", re.MULTILINE)
PERSON_RE = re.compile(
    r"^KB-Person:[ \t]+(?P<person>[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})[ \t]*$")

# The trailer the Library adds to a person commit made outside its own
# account (library-protocol §2.2, "A save made outside a Library account
# says so"). Its presence on an otherwise validly-signed commit is reported
# as "not isolated", never folded into the bypass list — it is the Library
# saying what it is, not a forgery.
PERSON_BOUNDARY_NONE_RE = re.compile(r"^KB-Person-Boundary:[ \t]*none[ \t]*$", re.MULTILINE)

# The route platform/contracts/library-protocol §2.2 serves for exactly this:
# `kb_audit` verifies a `KB-Person:` commit's signature against what the
# Library serves here, never a local file, environment variable or flag a
# process running as the operator could replace.
SIGNER_PATH = "/reference/person-saves/signer"
SIGNER_PRINCIPAL = "convivy-library"
_SIGNER_LINE_PREFIX = f'{SIGNER_PRINCIPAL} namespaces="git" ssh-ed25519 '
# Anchored both ends (`\A`/`\Z`, not `^`/`$`, which in Python match before a
# trailing newline too) so this is exactly one line and nothing more: no
# embedded newline carrying a second principal or key, no trailing option
# such as `cert-authority`, and only base64 in the key. `write_text` below
# puts this value verbatim into the file git trusts as `allowedSignersFile`,
# where ssh-keygen's format treats each line as an independent grant.
_SIGNER_LINE_RE = re.compile(r"\A" + re.escape(_SIGNER_LINE_PREFIX) + r"[A-Za-z0-9+/]+=*\Z")
_SIGNER_TIMEOUT_S = 10

# The legacy `scribe apply` cage's prose signature, and the provenance it states.
SCRIBE_RE = re.compile(r"Applied via `agentctl scribe apply`")
SCRIBE_PROV_RE = re.compile(r"Provenance:\s*(?P<prov>[^.]+)\.")

# Provenances that write main directly, which is what the weekly read-back exists
# to surface. `in-session` rests on an agent's own attestation; `person` rests on
# a verified assertion — a Cloudflare Access assertion `kb apply` verifies itself,
# or a signed save the Library verifies before committing (platform/decisions/
# 0104) — and is listed so the read-back sees every direct write to main.
ATTESTED = ("in-session", "person")

# Never the bare name — see the module docstring's "THE VERIFIER AND THE git
# THAT RUNS IT ARE BOTH PINNED BY ABSOLUTE PATH" note. Each name is the
# OS-shipped binary at this exact path, confirmed present. `GIT` also needs
# >= 2.34, the first version `gpg.format=ssh` works; `SSH_KEYGEN` carries no
# such floor of its own, since it is openssh's verifier, not git's. Confirmed
# both on macOS (`/usr/bin/git` 2.54.0, `/usr/bin/ssh-keygen` the OS-shipped
# OpenSSH binary) and on the convivy-linux CI runner's Ubuntu 24.04 image,
# where git installs from the git-core PPA to the same path at 2.55.0
# (platform/runbooks/standing-up-the-linux-ci-box) and `openssh-client`
# (installed by `.github/workflows/ci.yml`'s "install openssh-client" step,
# PR 1157 round 1) installs `ssh-keygen` there too. The absolute path is not
# the whole guard on macOS, where `/usr/bin/git` is itself a Command Line
# Tools dispatch stub `DEVELOPER_DIR` can redirect to a different binary
# entirely, and a redirected git controls the environment `ssh-keygen` runs
# under as its `gpg.ssh.program` child — see the module docstring's
# "PINNING THE PATH IS NOT THE END OF IT" note. `_verify_person_commit`
# closes that by running under a built-from-nothing environment, not by
# pinning anything further
# here.
SSH_KEYGEN = "/usr/bin/ssh-keygen"
GIT = "/usr/bin/git"

# No revocation list at all — confirmed present and empty on both macOS and
# the CI runner's Ubuntu image. `_verify_person_commit` pins
# `gpg.ssh.revocationFile` to this rather than leaving it unset, or a value
# in the knowledge checkout's own `.git/config` does the job in reverse: it
# marks the Library's real key revoked and turns a genuine signature into a
# false alarm (reviewer + security-reviewer, PR 1157 round 4) — see that
# function's docstring.
_NO_REVOCATION_FILE = "/dev/null"


def _unusable_absolute_path(path: str) -> "str | None":
    """`None` when `path` is an executable file, else why it is not. Never
    falls back to a `PATH` lookup — that is exactly the substitution
    `SSH_KEYGEN`/`GIT` exist to avoid."""
    return None if os.access(path, os.X_OK) else f"{path} is missing or not executable"


def _git(*a, root: Path | None = None, git_bin: str = GIT,
         env: dict | None = None) -> subprocess.CompletedProcess:
    # Every caller in this module now passes `git_bin=GIT` and
    # `env=_VERIFY_COMMIT_ENV` explicitly — `_verify_person_commit`,
    # `_repo_integrity_problem`, and (round 7) the `log`/`show` calls in
    # `audit()`, which used to run under a bare `"git"` and this process's
    # own inherited environment (`publish_scan.no_replace_env()` with no
    # base), the gap security-reviewer PR 1157 round 7 closed: an inherited
    # `GIT_DIR` could point `log`/`show` at an entirely different repository
    # than the one `_repo_integrity_problem`'s `fsck --full` had just
    # checked clean (module docstring, "JUDGING THE REAL STORE..."). The
    # defaults are pinned the same way the callers are, not left dangerous,
    # so a caller added later cannot reintroduce the gap by omission.
    return subprocess.run([git_bin, "-C", str(root or KNOWLEDGE), *a],
                          capture_output=True, text=True, check=False,
                          env=_VERIFY_COMMIT_ENV if env is None else env)


# The environment every git invocation in this module that can affect a
# verdict runs under (round 7: `_verify_person_commit`'s `verify-commit`,
# `_repo_integrity_problem`'s `rev-parse`/`fsck --full`, and `audit()`'s
# `log`/`show`) — built from nothing, never `os.environ` filtered by a
# deny-list, so that a variable this list does not name cannot reach any of
# them no matter which one turns out to matter next (module docstring,
# "PINNING THE PATH IS NOT THE END OF IT"). `PATH` is the one input
# confirmed necessary by hand: without it, `/usr/bin/git`'s own dispatch to
# `xcrun` has nothing to resolve `xcrun` itself against. `HOME` is left out
# entirely rather than pointed at an empty directory: confirmed by hand that
# `git verify-commit` needs no `~/.gitconfig` at all when every value it
# reads is pinned by `-c`, so there is nothing for a `HOME` to stand in for;
# confirmed by hand too that `log`/`show` need no `~/.gitconfig` either. No
# locale variable is set either: `verify-commit`'s pass/fail decision reads
# only `returncode`, never git's or ssh-keygen's stdout/stderr text, so no
# output needs a stable encoding to be parsed correctly there; `log`/`show`
# do parse stdout, but `--format=%aI`'s ISO-8601 timestamp and the raw
# subject/body/filename bytes they emit are not locale-dependent, confirmed
# by hand against this platform's git. `publish_scan.no_replace_env` layers
# `GIT_NO_REPLACE_OBJECTS` and `GIT_GRAFT_FILE` on top (module docstring, "A
# FORGED COMMIT CAN HIDE BEHIND A GENUINE ONE'S OBJECT") — independent of
# the built-from-nothing base: the base keeps every other
# environment-mediated substitution out, including a redirected repository
# (module docstring, "JUDGING THE REAL STORE IS WORTHLESS..."), and the
# layering keeps a sha itself reading as its own real object rather than a
# replaced or grafted stand-in.
_VERIFY_COMMIT_ENV = publish_scan.no_replace_env({"PATH": "/usr/bin:/bin"})


def _repo_integrity_problem(root: Path, rev: str) -> "str | None":
    """`None` when `root`'s own `.git` state can be trusted enough to judge a
    single commit reachable from `rev`, else why not (module docstring,
    "NEITHER A REPLACE REF NOR A GRAFT IS EVEN NEEDED"). `audit` calls this,
    with `rev` already resolved to the exact sha it is about to walk, before
    reading a single commit, and folds a non-`None` result into the SAME
    `error` outcome an unreadable ref already produces — covering every
    commit in the range, not only `KB-Person:` ones, because a hidden or
    substituted parent can change what corroboration sees for any commit
    downstream of it.

    Two checks, in the order a forged history would actually hit them:

    1. A SHALLOW REPOSITORY IS REFUSED OUTRIGHT. `git rev-parse
       --is-shallow-repository` is the one way to ask this without reading
       `.git/shallow` by hand (a format git does not document and has
       changed before). A real shallow clone is a legitimate reason this
       could read `true` — this module runs against a full working
       checkout, never a shallow one, so there is no false-positive case to
       weigh against refusing it.
    2. `git fsck --full <rev>` MUST FIND NO INTEGRITY PROBLEM. `fsck`
       recomputes the hash of every object reachable from `rev` — loose or
       packed, including one reachable only through
       `objects/info/alternates` — against the path or index entry that
       object is stored under, and reports a mismatch as an error with a
       non-zero exit. Confirmed by hand, on this platform's git, for a
       substituted commit object, a substituted tree object, and one
       reached only through an alternate. Also confirmed by hand: an
       ordinary repository with amended or rebased-away commits still exits
       0 — `fsck` reports a dangling object as information, not an error, so
       this guard does not cry wolf on normal history churn. `rev` is
       REQUIRED, not optional: `fsck` given no revision at all also walks
       the connectivity of every ref in the repository, including ones this
       audit never reads, and failed that check — "refs/remotes/origin/HEAD:
       invalid sha1 pointer 00000...0" — on nothing worse than a dangling
       `origin/HEAD` symref left behind by an ordinary `fetch --prune`
       deleting `refs/remotes/origin/main` (the exact scenario
       `tests/test_kb_origin_ref_qualified.py` exists to exercise), for a
       reason that has nothing to do with this round's finding. Scoping to
       `rev` keeps the hash-path check and drops that unrelated,
       whole-repository ref-health check.

    Both calls run under `_VERIFY_COMMIT_ENV`, pinned to `GIT`, the same
    reason `_verify_person_commit`'s call does: a hijacked `git` on `PATH` or
    a redirected `DEVELOPER_DIR` could otherwise report this guard itself
    clean regardless of what `root` actually holds. A missing or
    non-executable `GIT` is reported through `_unusable_absolute_path`
    rather than let `subprocess.run` raise, the same failure mode
    `_verify_person_commit`'s own callers already handle.
    """
    tool_reason = _unusable_absolute_path(GIT)
    if tool_reason:
        return tool_reason

    r = _git("rev-parse", "--is-shallow-repository", root=root, git_bin=GIT,
             env=_VERIFY_COMMIT_ENV)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()
        return f"could not tell whether it is a shallow repository: {detail or 'no detail'}"
    if r.stdout.strip() == "true":
        return ("it is a shallow repository: a shallow boundary can hide a commit from "
                "the first-parent walk, and no environment variable disables it the way "
                "GIT_GRAFT_FILE disables a grafts entry")

    r = _git("fsck", "--full", rev, root=root, git_bin=GIT, env=_VERIFY_COMMIT_ENV)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip().splitlines()
        return (f"git fsck --full exited {r.returncode}: "
                f"{detail[0] if detail else 'no detail'}")
    return None


def fetch_signer_line() -> "tuple[str | None, str | None]":
    """`GET /reference/person-saves/signer` on the Library's address (library-
    protocol §2.2) — the one input a `KB-Person:` commit's signature is
    verified against. Returns `(line, None)` on success, or `(None, reason)`
    when the route could not be read.

    The address is `vault_plane.fixed_library_url`, which ignores
    `LIBRARY_BASE_URL` (and `VAULTS_ON_LIBRARY`) — the same read
    `bin/agentctl`'s `_library_get` makes for its own trusted read, for
    the same reason: the result decides whether a `KB-Person:` commit's
    signature is accepted, so the process running the audit must not be able
    to repoint it by setting an environment variable (platform/decisions/
    0104). The credential is read only from `signal_client.TOKEN_FILE` — the
    same token `_library_get` presents for a `/reference/documents` read,
    which needs the same `reference.read` capability. Never a local file,
    environment variable or flag of this module's own: the whole point of
    the route is that the audit verifies against what the Library serves,
    not a copy a process running as the operator could replace.

    Unreadable covers a missing or empty credential, a non-200 answer, a
    malformed body, and a network error — every one of them returns a reason
    rather than raising, so a caller can fold it into a report instead of
    crashing the audit.
    """
    try:
        tok = signal_client.TOKEN_FILE.read_text().strip()
    except OSError as e:
        return None, (f"the credential at {signal_client.TOKEN_FILE} is unreadable "
                      f"({type(e).__name__})")
    if not tok:
        return None, f"the credential at {signal_client.TOKEN_FILE} is empty"

    req = urllib.request.Request(vault_plane.fixed_library_url(SIGNER_PATH),
                                 headers=vault_plane.library_headers(token=tok))
    try:
        with urllib.request.urlopen(req, timeout=_SIGNER_TIMEOUT_S) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return None, f"the Library answered HTTP {e.code} for {SIGNER_PATH}"
    except (urllib.error.URLError, OSError) as e:
        return None, f"the Library is unreachable ({type(e).__name__})"
    if status != 200:
        return None, f"the Library answered HTTP {status} for {SIGNER_PATH}"
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        return None, f"the Library's answer at {SIGNER_PATH} was not valid JSON ({type(e).__name__})"
    if not isinstance(body, dict):
        return None, f"the Library's answer at {SIGNER_PATH} was not a JSON object"
    line = body.get("allowed_signers")
    if not isinstance(line, str) or not _SIGNER_LINE_RE.fullmatch(line):
        return None, (f"the Library's answer at {SIGNER_PATH} carried no valid "
                      f"{_SIGNER_LINE_PREFIX!r} allowed_signers line")
    return line, None


def _verify_person_commit(sha: str, allowed_signers_path: str, *,
                          root: Path) -> "tuple[bool, str | None]":
    """Verify commit `sha`'s signature against the one-line allowed-signers
    file at `allowed_signers_path`, under principal `convivy-library` — the
    SSH commit-signing format the Library signs every person commit with
    (library-protocol §2.2).

    `gpg.*`/`gpg.ssh.*` is git's whole config surface for a signature check
    (git-config(1)) — confirmed exhaustive against the compiled string
    table of both the macOS Command Line Tools' git 2.54.0 and the CI
    runner's git-core-PPA git 2.55.0, which list the same nine keys. Four
    never reach this path, so they need no pin: `gpg.program` and
    `gpg.openpgp.program` name the OpenPGP verifier, not read once
    `gpg.format=ssh` is pinned; `gpg.x509.program` names the x509 verifier,
    same reason; `gpg.ssh.defaultKeyCommand` only runs when signing, never
    verifying. The other five are pinned here through `-c`, each because
    ordinary config resolution — including the knowledge checkout's own
    `.git/config`, writable by any process running as the operator
    (platform/decisions/0104's threat model) — would otherwise decide the
    answer instead of a real signature check:

    - `gpg.ssh.allowedSignersFile` — which keys are trusted at all; a
      repo-config value could point the check at a different file entirely.
    - `gpg.format` — selects the SSH signature path; a repo-config value
      could switch verification to the OpenPGP path instead, where a
      different subset of the five above would take over.
    - `gpg.ssh.program` — which binary git hands the check to; a
      replacement here can report "good" for any signature, unconditionally
      (reviewer + security-reviewer, PR 1157 round 1).
    - `gpg.ssh.revocationFile` — confirmed by hand: a repo-config value
      naming a file that lists the Library's own real key makes
      `ssh-keygen` report that key revoked, and a genuinely Library-signed
      commit then reads as unverified rather than verified — a good
      signature misread as bad, not a bad one misread as good, but the
      module docstring's "an audit that cries wolf" failure all the same
      (reviewer + security-reviewer, PR 1157 round 4). Pinned to
      `_NO_REVOCATION_FILE`.
    - `gpg.minTrustLevel` — confirmed by hand both ways: raising it (e.g.
      `ultimate`) past what `gpg.ssh.allowedSignersFile` can ever grant
      (`fully`, git-config(1)) reproduces the same false-"unverified"
      failure as `gpg.ssh.revocationFile` above, through a different key;
      lowering it (`undefined`, `never`) does NOT let an unlisted or
      revoked key verify — git still answers "No principal matched."/
      "Could not verify signature." either way, because
      `gpg.ssh.allowedSignersFile`'s own trust grant (`fully` when listed
      and unrevoked, `undefined` otherwise) is what `minTrustLevel`
      compares against, not a floor it can hand out by itself. Pinned to
      `undefined` — git-config(1)'s own documented default for a non-merge
      verification — so no repo-config value can raise it.

    NO FLAG OR ENVIRONMENT VARIABLE SUPPRESSES REPO-LOCAL CONFIG FOR THIS
    CALL: `GIT_CONFIG_NOSYSTEM`/`GIT_CONFIG_GLOBAL` redirect the system- and
    global-scope tiers, never a repo's own `.git/config` — confirmed by
    hand — and that tier cannot be skipped some other way here, since this
    call must run against the real commit object in the real knowledge
    checkout. With the config surface this small and exhaustively
    enumerated above, pinning the five keys that matter through `-c`
    (which always outranks a file value for the same key) closes it
    completely without needing such a mechanism.

    The `git` run itself is pinned to `GIT`, not the bare name `_git()`'s
    other callers use: a `git` placed ahead of the real one on `PATH` would
    decide this call's verdict regardless of which `-c` flags it carries,
    since those flags are only ever interpreted by whichever binary that
    name resolves to.

    The call runs under `_VERIFY_COMMIT_ENV`, not this process's own
    environment: on macOS, `GIT` is itself a Command Line Tools dispatch
    stub steered by `DEVELOPER_DIR`, that hands off to whichever actual
    binary sits under the directory it names, so the absolute-path pin
    above does not by itself stop a planted binary from deciding this
    call's verdict — only an environment with no `DEVELOPER_DIR` in it does
    (module docstring, "PINNING THE PATH IS NOT THE END OF IT"; reviewer +
    security-reviewer, PR 1157 round 3). `SSH_KEYGEN` is the OS-shipped
    OpenSSH binary, not a stub, but it still runs under the scrubbed
    environment regardless, because git launches it as its
    `gpg.ssh.program` child under whichever environment git itself
    received. The same scrub also drops every `GIT_*`/`SSH_*`/`DYLD_*`/
    `LD_*` variable that could otherwise redirect config, the SSH program,
    or dynamic-library loading for either binary.

    Returns `(True, None)` when git accepts the signature, else `(False,
    why)` — covering no signature at all, a malformed one, and a valid
    signature by a key other than the one line this file carries.
    """
    r = _git("-c", f"gpg.ssh.allowedSignersFile={allowed_signers_path}",
             "-c", "gpg.format=ssh", "-c", f"gpg.ssh.program={SSH_KEYGEN}",
             "-c", f"gpg.ssh.revocationFile={_NO_REVOCATION_FILE}",
             "-c", "gpg.minTrustLevel=undefined",
             "verify-commit", sha, root=root, git_bin=GIT, env=_VERIFY_COMMIT_ENV)
    if r.returncode == 0:
        return True, None
    detail = (r.stderr or r.stdout or "").strip()
    return False, detail or "carries no signature"


def _normalize_scribe_provenance(prose: str) -> str:
    """Map the legacy cage's prose provenance onto the ARCH-408 vocabulary.

    One vocabulary in the report, whichever cage wrote the commit — otherwise a
    reader has to know which era a commit came from to know whether it was
    attested, which is exactly the thing the report is meant to make obvious.
    """
    p = prose.lower()
    if "verifier" in p:
        return "verifier-pass"
    if "in-session" in p or "agreed in session" in p:
        return "in-session"
    return "scribe-unknown"


def corroborate(info: dict, changed: list[str]) -> dict:
    """Check a commit's CLAIM against what it actually changed.

    The trailer is prose. Nothing binds it to the commit, so a writer with push
    access can forge one — and the dangerous forgery is not a fake `in-session`,
    which still surfaces where a human skims it, but a fake NON-attested
    provenance like `verifier-pass`, which lands in neither list and only bumps a
    count. That is a bypass made invisible by claiming to be sanctioned
    (security review, #248).

    Five checks the forger cannot talk past, because each compares the claim to
    the commit's actual contents rather than to itself:

    1. A ROSTER OR PROFILE PATH IN A NON-MERGE COMMIT IS A BYPASS, whatever the
       trailer says. Those paths are PR-only under every provenance, so arriving
       any other way is definitionally unsanctioned. This is the strongest check:
       it is an invariant, not a heuristic.
    2. A SIGNED COMMIT CHANGES EXACTLY ONE FILE. Both cages stage a single path,
       so a multi-file commit carrying either signature could not have been
       written by one. Without this, naming a legitimate doc while smuggling a
       second file alongside it passes every other check.
    3. `generated` MUST NAME A REGISTERED GENERATOR PATH. The provenance is
       bounded by path at write time; a claim outside that bound is false.
    4. THE CLAIMED REF MUST BE A FILE THE COMMIT ACTUALLY TOUCHED. A trailer
       naming some innocuous doc on a commit that changed something else is
       forged on its face.
    5. A `person` CLAIM MUST CARRY A `KB-Person:` LINE. The cage cannot write the
       provenance without the line naming the verified email, so a claim with no
       line was typed by hand.

    An empty commit carrying a signature is also rejected: it wrote nothing, so
    no content bypassed anything, but the signature is still a false claim.

    A claim that fails any of these is reported as `unsigned` with the reason, so
    it lands in the bypass list rather than dissolving into a count.
    """
    if info["path"] == "pr":
        return info

    if not changed:
        # An empty commit carrying a cage signature wrote nothing, so no content
        # bypass occurred — but the signature is still false, and a claim that is
        # false about nothing is still a claim the audit should not accept
        # (security review, #248).
        if info["path"] in ("cage", "scribe"):
            return {**info, "path": "unsigned",
                    "why": "carries a cage signature but changed no files"}
        return info

    docs = [c for c in changed if c.endswith(".md") or "/profiles/" in c]

    # 1. PR-only paths, whatever was claimed.
    #
    # Delegated to `kb_writes.is_pr_only` rather than re-stating the rule, because
    # the copy that used to live here had drifted from it in two ways and both
    # mattered. It named `projects/shared/agents/` literally, so the step-5
    # re-file would have taken the roster out of the AUDIT while leaving it in the
    # cage — the two disagreeing about what is protected is worse than either
    # being wrong. And it compared case-SENSITIVELY, which is the exact bug
    # `is_pr_only` carries a docstring about: macOS is case-insensitive, so
    # `PROJECTS/SHARED/AGENTS/reviewer.md` opens the same inode and a
    # case-sensitive `startswith` waved it through.
    protected = [c for c in changed if kb_writes.is_pr_only(c)]
    if protected:
        return {**info, "path": "unsigned",
                "why": f"touches PR-only path {protected[0]} outside a PR"}

    # The single-file invariant covers BOTH cages, so it runs before the
    # cage-only checks. Each stages exactly one path (`git add <target>` in a
    # worktree reset to origin/main), so a multi-file commit carrying either
    # signature could not have been written by one. Verified across 60 days of
    # the real corpus: every cage and scribe commit touches exactly one file.
    if info["path"] in ("cage", "scribe") and len(changed) > 1:
        return {**info, "path": "unsigned",
                "why": f"a cage commit stages one file, but this changed "
                       f"{len(changed)} (including {changed[1]})"}

    if info["path"] != "cage":
        return info

    # The fifth check: the cage writes `person` and `KB-Person:` together, never one alone.
    if info.get("provenance") == "person" and not info.get("person"):
        return {**info, "path": "unsigned",
                "why": "claims `person` but carries no `KB-Person:` line"}

    # 2. `generated` is bounded by path; a claim outside the bound is false.
    #
    # The BOUND ITSELF comes from the cage, for the same reason the PR-only check
    # above does. This had its own hardcoded copy naming convivy and engineering,
    # so widening the cage for step 5's re-file would have left the audit flagging
    # every legitimate brief written to the new location as `unsigned` — and this
    # module's own docstring names that failure mode: an audit that cries wolf is
    # worse than none, because it converts a real signal into noise someone learns
    # to skip (security-reviewer, PR #341).
    #
    # The cage's pattern is STRICTER than the copy it replaces — `[a-z0-9][a-z0-9.-]*`
    # against `[^/]+` for the filename. That is the right direction: a filename the
    # cage would have refused did not reach main through the cage, so an audit that
    # accepted it was calling a bypass sanctioned. Every brief in the corpus is
    # lowercase-and-dashes, so nothing already written is newly flagged.
    if info.get("provenance") == "generated":
        bad = [c for c in docs if not kb_writes.GENERATED_PATH_RE.match(c)]
        if bad:
            return {**info, "path": "unsigned",
                    "why": f"claims `generated` but changed {bad[0]}, "
                           f"which no registered generator owns"}

    # 3. The claimed ref must be something the commit actually touched.
    ref = info.get("ref")
    if ref and ref not in changed:
        return {**info, "path": "unsigned",
                "why": f"trailer names {ref}, which this commit did not change"}
    return info


def classify(subject: str, body: str, *, is_merge: bool) -> dict:
    """One commit -> {path, provenance, ref, holder}.

    `path` is how it reached main: "pr" (a merge), "cage" (ARCH-408 trailer),
    "scribe" (the legacy cage), or "unsigned" — the bypass.
    """
    if is_merge:
        return {"path": "pr", "provenance": None, "ref": None, "holder": None}
    m = TRAILER_RE.search(body or "")
    if m:
        person = None
        if m.group("provenance") == "person":
            found = PERSON_LINE_RE.findall(body or "")
            p = PERSON_RE.match(found[0]) if len(found) == 1 else None
            person = p.group("person") if p else None
        return {"path": "cage", "provenance": m.group("provenance"),
                "ref": m.group("ref"), "holder": m.group("holder"),
                "person": person}
    if SCRIBE_RE.search(body or ""):
        prov = SCRIBE_PROV_RE.search(body or "")
        return {"path": "scribe",
                "provenance": _normalize_scribe_provenance(prov.group("prov") if prov else ""),
                "ref": None, "holder": None}
    return {"path": "unsigned", "provenance": None, "ref": None, "holder": None}


def audit(since: str = "7.days", ref: str = "origin/main", root: Path | None = None,
          *, fetch_signer=None) -> dict:
    """Walk main's first-parent history and classify how each commit arrived.

    FIRST-PARENT is the load-bearing choice. It walks the mainline only, so a
    merged PR counts once as its merge commit rather than dragging in every
    commit from the branch — those were reviewed as part of the PR, and counting
    them individually would swamp the report with work that already had eyes on
    it.

    `fetch_signer` is injected for testing, as `audit_access`'s `get` is below —
    `None` (every real caller) uses `fetch_signer_line`, the live read against
    the Library. It is called at most once per `audit()`, and only when this
    range holds at least one `KB-Person:` commit, so a window with none makes
    no network call and needs no credential.

    Before any of that, `_repo_integrity_problem` must find nothing wrong
    with `root`'s own `.git` state, scoped to the exact sha `rev` resolves
    to below (module docstring, "NEITHER A REPLACE REF NOR A GRAFT IS EVEN
    NEEDED") — a problem there makes this return the same `error` result an
    unreadable ref does, for every commit in the range, not only
    `KB-Person:` ones.
    """
    root = root or KNOWLEDGE
    fmt = "%H%x1f%an%x1f%aI%x1f%P%x1f%s%x1f%b%x1e"
    # `origin/main` is resolved to the exact remote-tracking ref's sha (git_refs):
    # a same-named tag or branch, or a tag standing in for an absent ref, would
    # otherwise hide unsigned commits from the audit. `ref` stays as given for messages.
    rev = ref
    if ref == "origin/main":
        rev = git_refs.origin_main_sha(root) or ""
        if not rev:
            return {"error": f"could not read {ref}: {git_refs.ORIGIN_MAIN_REF} does not exist in {root}",
                    "commits": [], "attested": [], "unsigned": [], "not_isolated": [],
                    "person_unjudged": None, "counts": {}}
    problem = _repo_integrity_problem(root, rev)
    if problem:
        return {"error": f"could not verify {root}'s own .git state: {problem}",
                "commits": [], "attested": [], "unsigned": [], "not_isolated": [],
                "person_unjudged": None, "counts": {}}
    # Runs under `_VERIFY_COMMIT_ENV`, pinned to `GIT` — the same environment
    # and binary `_repo_integrity_problem`'s own two calls just judged `root`
    # under, not this process's own inherited environment: an inherited
    # `GIT_DIR` could point this read at an entirely different repository
    # than the one `fsck --full` checked clean above, reading a commit built
    # elsewhere back as this sha's real one (security-reviewer, PR 1157
    # round 7; module docstring, "JUDGING THE REAL STORE..."). `_VERIFY_
    # COMMIT_ENV` already forces `GIT_NO_REPLACE_OBJECTS`/`GIT_GRAFT_FILE`,
    # so a `refs/replace`/grafts entry still cannot swap in a different
    # commit's subject/trailers for a sha in this walk either (module
    # docstring, "A FORGED COMMIT CAN HIDE BEHIND A GENUINE ONE'S OBJECT").
    r = _git("log", "--first-parent", f"--since={since}", f"--format={fmt}", rev, root=root,
             git_bin=GIT, env=_VERIFY_COMMIT_ENV)
    if r.returncode != 0:
        return {"error": f"could not read {ref}: {r.stderr.strip()}",
                "commits": [], "attested": [], "unsigned": [], "not_isolated": [],
                "person_unjudged": None, "counts": {}}

    commits = []
    for rec in r.stdout.split("\x1e"):
        rec = rec.strip("\n")
        if not rec.strip():
            continue
        parts = rec.split("\x1f")
        if len(parts) < 6:
            continue
        sha, author, when, parents, subject, body = parts[:6]
        is_merge = len(parents.split()) > 1
        info = classify(subject, body, is_merge=is_merge)
        if not is_merge:
            # What the commit ACTUALLY changed, to check its claim against —
            # same reason, and the same `git_bin=GIT`/`env=_VERIFY_COMMIT_ENV`
            # pin, as the `log` call above: this must come from the sha's
            # own real object, in the same object store `fsck --full`
            # checked, never a replaced, grafted, or store-redirected
            # stand-in.
            names = _git("show", "--name-only", "--format=", sha, root=root,
                        git_bin=GIT, env=_VERIFY_COMMIT_ENV)
            changed = [ln for ln in names.stdout.splitlines() if ln.strip()]
            info = corroborate(info, changed)
        commits.append({"sha": sha[:9], "author": author, "date": when[:10],
                        "subject": subject, "full_sha": sha,
                        "has_person_line": (not is_merge) and bool(PERSON_LINE_RE.search(body or "")),
                        "person_boundary_none": (not is_merge) and
                                                bool(PERSON_BOUNDARY_NONE_RE.search(body or "")),
                        **info})

    # Every `KB-Person:` commit that corroboration has not already called a
    # bypass gets its signature checked against the Library's signer
    # (library-protocol §2.2). A commit corroboration already flagged keeps
    # its own, more specific reason — re-checking it here would only
    # overwrite a clear "why" with a less specific one, for no change in
    # outcome (it is `unsigned` either way).
    not_isolated: list = []
    person_unjudged: dict | None = None
    person_idxs = [i for i, c in enumerate(commits)
                  if c["has_person_line"] and c["path"] != "unsigned"]
    if person_idxs:
        # Neither verifier binary this check depends on may be judged by a
        # `PATH` lookup (module docstring) — if either is missing or not
        # executable at its pinned absolute path, no `KB-Person:` commit can
        # be verified, and every one of them must read the same way a
        # signer-route failure does: not cleared, not a proven forgery,
        # never clean. `GIT` alone is not re-checked here: `audit` already
        # returned its own `error` result above if `_repo_integrity_problem`
        # found it missing or not executable, so execution never reaches
        # this line with a broken `GIT`.
        tool_reason = _unusable_absolute_path(SSH_KEYGEN)
        if tool_reason:
            for i in person_idxs:
                commits[i] = {**commits[i], "path": "unsigned", "unjudged": True,
                             "why": f"could not judge: {tool_reason}"}
            person_unjudged = {"count": len(person_idxs), "reason": tool_reason}
        else:
            fetch = fetch_signer or fetch_signer_line
            line, reason = fetch()
            if line is None:
                for i in person_idxs:
                    commits[i] = {**commits[i], "path": "unsigned", "unjudged": True,
                                 "why": f"could not judge: the Library's signer could not "
                                        f"be read ({reason})"}
                person_unjudged = {"count": len(person_idxs), "reason": reason}
            else:
                with tempfile.TemporaryDirectory() as tmp:
                    allowed_signers_path = str(Path(tmp) / "allowed_signers")
                    Path(allowed_signers_path).write_text(line + "\n")
                    for i in person_idxs:
                        c = commits[i]
                        ok, why = _verify_person_commit(c["full_sha"], allowed_signers_path, root=root)
                        if not ok:
                            commits[i] = {**c, "path": "unsigned",
                                         "why": f"claims KB-Person but the signature is not "
                                                f"the Library's: {why}"}
                        elif c["person_boundary_none"]:
                            not_isolated.append(c)

    counts: dict = {}
    for c in commits:
        counts[c["path"]] = counts.get(c["path"], 0) + 1

    return {
        "since": since,
        "commits": commits,
        # What agents claimed the operator agreed to.
        "attested": [c for c in commits if c["provenance"] in ATTESTED],
        # Neither cage nor PR: the invariant says this set should be empty.
        "unsigned": [c for c in commits if c["path"] == "unsigned"],
        # A validly Library-signed person commit made outside the Library's
        # own account — reported, never folded into `unsigned` (it is not a
        # forgery, the Library is saying what it is).
        "not_isolated": not_isolated,
        # Set only when the Library's signer route could not be read and at
        # least one `KB-Person:` commit therefore could not be judged.
        "person_unjudged": person_unjudged,
        "counts": counts,
    }


def render(result: dict) -> str:
    """A report meant to be skimmed, with the thing that needs action first."""
    if result.get("error"):
        return f"kb audit: {result['error']}"

    counts = result["counts"]
    lines = [f"KB write audit — last {result['since']}",
             f"  {counts.get('pr', 0)} via PR · {counts.get('cage', 0)} via the cage · "
             f"{counts.get('scribe', 0)} via legacy scribe · "
             f"{counts.get('unsigned', 0)} unsigned"]

    unsigned = result["unsigned"]
    # An unjudged `KB-Person:` commit is not a proven bypass — the Library's
    # signer route could not be read, so its signature is simply unknown —
    # but it still has to read as not clean, which is why it is folded into
    # `unsigned` rather than kept out of it entirely (see `audit`). Split
    # them apart here so the report does not call an unverified commit a
    # proven one.
    bypassed = [c for c in unsigned if not c.get("unjudged")]
    unjudged = [c for c in unsigned if c.get("unjudged")]
    if bypassed:
        lines.append("")
        lines.append(f"BYPASSED BOTH SANCTIONED PATHS ({len(bypassed)}) — neither a cage "
                     f"write nor a PR merge:")
        for c in bypassed:
            why = f"  — {c['why']}" if c.get("why") else ""
            lines.append(f"  {c['sha']}  {c['date']}  {c['author']}  {c['subject'][:70]}{why}")
        lines.append("  Each of these reached main without review or provenance. The "
                     "ARCH-395 hook does not catch them: it blocks committing ON main, "
                     "not pushing TO it from a branch.")

    if unjudged:
        lines.append("")
        lines.append(f"COULD NOT JUDGE PERSON COMMITS ({len(unjudged)}) — the Library's "
                     f"signer route could not be read, so these KB-Person: commits are "
                     f"UNVERIFIED rather than cleared; treat this audit as not clean:")
        for c in unjudged:
            lines.append(f"  {c['sha']}  {c['date']}  {c['author']}  {c['subject'][:70]}  — {c['why']}")

    not_isolated = result.get("not_isolated") or []
    if not_isolated:
        lines.append("")
        lines.append(f"KB-PERSON COMMIT NOT ISOLATED ({len(not_isolated)}) — validly signed, "
                     f"but the Library ran outside its own account for this save "
                     f"(KB-Person-Boundary: none):")
        for c in not_isolated:
            lines.append(f"  {c['sha']}  {c['date']}  {c['subject'][:70]}")

    attested = result["attested"]
    lines.append("")
    if attested:
        lines.append(f"WRITTEN ON ATTESTATION ({len(attested)}) — these commits claim "
                     f"an agent's word or a person's verified edit; skim for "
                     f"anything you do not recognise:")
        for c in attested:
            who = f"  [{c['holder']}]" if c.get("holder") else ""
            if c.get("provenance") == "person" and c.get("person"):
                who += f" person={c['person']}"
            lines.append(f"  {c['sha']}  {c['date']}  {c['subject'][:80]}{who}")
    else:
        lines.append("WRITTEN ON ATTESTATION (0) — nothing to review.")

    return "\n".join(lines)


# --- who could write -----------------------------------------------------


def _workflow_grants_contents_write(doc: dict) -> bool:
    """True when *doc* (a parsed workflow file) declares, at the workflow level
    or any job's level, a `permissions:` block that grants `contents: write` —
    either directly, or via the `write-all` shorthand, which grants every scope
    including `contents`."""
    def grants(perms) -> bool:
        if perms == "write-all":
            return True
        return isinstance(perms, dict) and perms.get("contents") == "write"

    if grants(doc.get("permissions")):
        return True
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job in jobs.values():
            if isinstance(job, dict) and grants(job.get("permissions")):
                return True
    return False


def _flatten(value) -> str:
    """Collapse every line break embedded in *value* — anything taken
    from a GitHub response, such as a file name or a `yaml.safe_load` error
    quoting a workflow file's own bytes — to a single space, so it cannot
    read in a rendered report as a line `render_access` wrote itself. Joins
    on `str.splitlines()` rather than a hand-listed character class, so it
    collapses exactly the set `bin/launch-weekly-kb-audit`'s
    `splitlines()`-based sanitising would otherwise split on, which runs too
    late to flatten it itself (security-reviewer, PR #803 round 2)."""
    return " ".join(str(value).splitlines())


def audit_access(get, *, org: str, repo: str) -> dict:
    """Who COULD write to *repo*, per GitHub's live settings, against the
    recorded baseline above. `get(path) -> (status_code, payload)` is injected
    so this never makes a network call itself — the live GitHub client lives in
    `main()`, below, and tests supply a fake.

    Returns `{"findings": [...], "unreadable": [...]}`. A surface GitHub did not
    answer with 200 lands in `unreadable`, never silently folded into "nothing
    found" — the exact blind spot this check exists to not repeat (see the
    module docstring). `findings` carries every drift from the recorded
    baseline; an entry with `critical: True` is an un-suspension, the one
    `render_access` sorts to the top, per the issue that asked for this check.

    `get` can raise `urllib.error.URLError` (`github_app.request` catches only
    `HTTPError`, so a DNS failure or a refused connection escapes it) or a bare
    `TimeoutError` (`github_app.request`'s own `try` wraps `urlopen` and
    `resp.read()` together, but a timeout during `resp.read()` — the connection
    succeeds and the response is merely slow to finish arriving — raises
    `TimeoutError`, which is not a `URLError`). Both are caught here, as the
    common base `OSError`, per call, and folded into that call's surface as
    `unreadable`, same as a non-200 response, so a network blip or a slow read
    reads as "this surface could not be read" rather than crashing `main()`
    with Python's default exit 1, a code the job's exit-code table does not
    reserve for this (reviewer, PR #803 round 1; security-reviewer, round 2).
    """
    findings: list[dict] = []
    unreadable: list[dict] = []

    def safe_get(path: str):
        try:
            return get(path)
        except OSError as e:
            # `code` becomes a descriptive string rather than a status int, so
            # it still reads correctly through every "returned {code}" message
            # below without each one needing its own network-error branch.
            # `OSError`, not `urllib.error.URLError`, so a bare `TimeoutError`
            # raised from `resp.read()` lands here too, not just one raised
            # from `urlopen` itself.
            return f"network error: {e}", None

    expected_collaborators = _expected_collaborators()
    if expected_collaborators is None:
        unreadable.append({"surface": "collaborators",
                           "why": f"operator config at {operator_config.config_path()} "
                                  f"has no github_login, so the expected collaborator "
                                  f"is unconfigured"})
    else:
        code, payload = safe_get(f"/repos/{repo}/collaborators")
        if code != 200 or not isinstance(payload, list):
            unreadable.append({"surface": "collaborators",
                               "why": f"GET /repos/{repo}/collaborators returned {code}"})
        else:
            got = {(c.get("login"), c.get("role_name")) for c in payload if isinstance(c, dict)}
            if got != expected_collaborators:
                findings.append({"surface": "collaborators",
                                 "why": f"collaborators are {sorted(got)}, expected "
                                        f"{sorted(expected_collaborators)}"})

    code, payload = safe_get(f"/repos/{repo}/teams")
    if code != 200 or not isinstance(payload, list):
        unreadable.append({"surface": "teams",
                           "why": f"GET /repos/{repo}/teams returned {code}"})
    elif payload:
        findings.append({"surface": "teams",
                         "why": f"{len(payload)} team(s) have repository access, expected "
                                f"none: {[t.get('slug') for t in payload if isinstance(t, dict)]}"})

    code, payload = safe_get(f"/repos/{repo}/actions/permissions/workflow")
    if code != 200 or not isinstance(payload, dict):
        unreadable.append({"surface": "workflow permissions",
                           "why": f"GET /repos/{repo}/actions/permissions/workflow "
                                  f"returned {code}"})
    else:
        for key, expected in EXPECTED_WORKFLOW_PERMISSIONS.items():
            if payload.get(key) != expected:
                findings.append({"surface": "workflow permissions",
                                 "why": f"{key} is {payload.get(key)!r}, expected {expected!r}"})

    code, payload = safe_get(f"/repos/{repo}")
    default_branch = payload.get("default_branch") if code == 200 and isinstance(payload, dict) else None
    if code != 200 or not default_branch:
        unreadable.append({"surface": "workflow files",
                           "why": f"GET /repos/{repo} returned {code}; could not "
                                  f"resolve the default branch"})
    else:
        code, payload = safe_get(f"/repos/{repo}/contents/.github/workflows?ref={default_branch}")
        if code == 404:
            pass  # no workflows directory at all; nothing to check
        elif code != 200 or not isinstance(payload, list):
            unreadable.append({"surface": "workflow files",
                               "why": f"GET /repos/{repo}/contents/.github/workflows "
                                      f"returned {code}"})
        else:
            for entry in payload:
                name = entry.get("name") or "" if isinstance(entry, dict) else ""
                if not (name.endswith(".yml") or name.endswith(".yaml")):
                    continue
                fcode, fpayload = safe_get(f"/repos/{repo}/contents/.github/workflows/{name}"
                                      f"?ref={default_branch}")
                if fcode != 200 or not isinstance(fpayload, dict) or "content" not in fpayload:
                    unreadable.append({"surface": "workflow files",
                                       "why": f"could not read {_flatten(name)} ({fcode})"})
                    continue
                try:
                    text = base64.b64decode(fpayload["content"]).decode("utf-8", "replace")
                    doc = yaml.safe_load(text)
                except Exception as e:
                    # `e` is a `yaml.safe_load` error quoting the workflow
                    # file's own bytes — content from the audited repo, not
                    # from this job — and PyYAML's own multi-line error text
                    # must not survive into the report as extra lines
                    # (security-reviewer, PR #803 round 2).
                    unreadable.append({"surface": "workflow files",
                                       "why": f"could not parse {_flatten(name)}: {_flatten(e)}"})
                    continue
                if isinstance(doc, dict) and _workflow_grants_contents_write(doc):
                    findings.append({"surface": "workflow files",
                                     "why": f"{_flatten(name)} declares a permissions block "
                                            f"granting contents: write"})

    code, payload = safe_get(f"/orgs/{org}/installations?per_page=100")
    installations = payload.get("installations") if code == 200 and isinstance(payload, dict) else None
    if code != 200 or not isinstance(installations, list):
        unreadable.append({"surface": "installations",
                           "why": f"GET /orgs/{org}/installations returned {code}"})
    elif isinstance(payload.get("total_count"), int) and payload["total_count"] > len(installations):
        unreadable.append({"surface": "installations",
                           "why": f"the org reports {payload['total_count']} installations but "
                                  f"this page returned {len(installations)}; refusing to treat "
                                  f"an unread page as absence"})
    else:
        live_by_slug = {inst.get("app_slug"): inst for inst in installations
                        if isinstance(inst, dict) and inst.get("app_slug")}
        for slug, inst in live_by_slug.items():
            expected = EXPECTED_INSTALLATIONS.get(slug)
            if expected is None:
                findings.append({"surface": "installations",
                                 "why": f"new installation {slug!r} (id {inst.get('id')}), "
                                        f"not in the recorded baseline"})
                continue
            if "repository_selection" in expected and \
                    inst.get("repository_selection") != expected["repository_selection"]:
                findings.append({"surface": "installations",
                                 "why": f"{_flatten(slug)}: repository_selection is "
                                        f"{inst.get('repository_selection')!r}, expected "
                                        f"{expected['repository_selection']!r}"})
            for perm_key, perm_val in expected.get("permissions", {}).items():
                live_val = (inst.get("permissions") or {}).get(perm_key)
                if live_val != perm_val:
                    findings.append({"surface": "installations",
                                     "why": f"{_flatten(slug)}: permissions.{perm_key} is "
                                            f"{live_val!r}, expected {perm_val!r}"})
            live_suspended = bool(inst.get("suspended_at"))
            if live_suspended != expected["suspended"]:
                findings.append({"surface": "installations",
                                 "why": f"{_flatten(slug)}: suspended_at is "
                                        f"{inst.get('suspended_at')!r}, expected "
                                        f"{'suspended' if expected['suspended'] else 'active'}",
                                 "critical": expected["suspended"] and not live_suspended})
        for slug in EXPECTED_INSTALLATIONS:
            if slug not in live_by_slug:
                findings.append({"surface": "installations",
                                 "why": f"{slug}: no longer appears in the installations "
                                        f"list (expected, recorded baseline)"})

    return {"findings": findings, "unreadable": unreadable}


def render_access(result: dict) -> str:
    """A report meant to be skimmed, with an un-suspension — the issue's own
    "probably the most important one this check can raise" — sorted first."""
    findings = sorted(result["findings"], key=lambda f: not f.get("critical"))
    unreadable = result["unreadable"]

    lines = ["KB access audit — who could write to the audited repo, per GitHub's "
             "live settings"]

    if unreadable:
        lines.append("")
        lines.append(f"COULD NOT READ ({len(unreadable)}) — never counted as a pass:")
        for u in unreadable:
            lines.append(f"  {u['surface']}: {u['why']}")

    if findings:
        lines.append("")
        lines.append(f"DRIFT FROM THE RECORDED EXPECTATION ({len(findings)}):")
        for f in findings:
            lead = "UN-SUSPENDED — " if f.get("critical") else ""
            lines.append(f"  {lead}{f['surface']}: {f['why']}")

    if not unreadable and not findings:
        lines.append("")
        lines.append("Every surface read as expected; nothing to review.")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """The live CLI entry point `bin/launch-weekly-kb-audit` runs as its own
    `python3.11 kb_audit.py` process, separate from `audit`/`render` above,
    which agentctl's `kb audit` calls. Those reach the network only to verify
    a `KB-Person:` commit's signature against the Library's signer route
    (`fetch_signer_line`), and only when the audited range holds one.

    Authenticates as the install's own GitHub App (github_app.py) — the
    org-wide read credential this platform already mints scoped tokens from
    elsewhere (bin/pr-state-capture), never `gh`, which rides
    the operator's personal OAuth token and whose reach this job has no
    business holding.

    Exit 0: every surface read clean. 2: at least one surface could not be
    read. 4: every surface read, and at least one carries a drift from the
    recorded baseline. 2 takes priority over 4 when both apply, because an
    unreadable surface is the one thing this exit code must never let read as
    healthy.
    """
    import github_app as GA  # noqa: PLC0415 — only the live entry point needs it

    # The audited repo, from the project registry rather than a literal here —
    # the Library's own unit is where `knowledge`'s owning org/repo is
    # registered.
    repo = projects.repo_github_slug("knowledge")
    owner = repo.split("/")[0]

    try:
        app = GA.installed_app()
    except GA.Unreadable as e:
        print(f"kb access audit: {e}")
        return 2
    key_path, app_id = app.key_path, app.app_id

    problem = GA.key_problem(key_path, label="the install's GitHub App")
    if problem:
        print(f"kb access audit: {problem}")
        return 2
    try:
        jwt = GA.app_jwt(key_path, app_id)
        inst = GA.installation_for_owner(jwt, owner, label="the install's GitHub App")
        inst_id = str(inst.get("id") or "")
        if not inst_id:
            raise GA.Unreadable("the installation carries no id")
        # Scoped to convivy/knowledge alone, as kb_merge.py already does for
        # this same App (lib/agent-platform/kb_merge.py:666-668) — every read
        # below is against that one repo, so a token with org-wide reach would
        # cost nothing to avoid and widen the blast radius of any future leak
        # (reviewer + security-reviewer, PR #803 round 1).
        token = GA.installation_token(jwt, inst_id,
                                      repositories=[repo.split("/")[1]],
                                      permissions={"contents": "read", "metadata": "read"})
    except GA.Unreadable as e:
        print(f"kb access audit: {e}")
        return 2

    def get(path: str):
        return GA.request("GET", f"{GA.API}{path}", token, None)

    result = audit_access(get, org=owner, repo=repo)
    print(render_access(result))
    if result["unreadable"]:
        return 2
    return 4 if result["findings"] else 0


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))
