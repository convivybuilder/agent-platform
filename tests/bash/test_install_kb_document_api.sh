#!/bin/bash
# Tests for bin/install-kb-document-api — the deploy-pin installer for the
# com.convivy.kb-document-api launchd job (platform/decisions/0059, CQ·657,
# platform/specs/kb-document-api-plan Decision 5/6). Mirrors
# tests/bash/test_install_run_register_api.sh's fixture shape: every run is
# hermetic, HOME points at a tmp dir, and the source repo is a from-scratch
# fixture (not this checkout) except where a scenario is explicitly marked as
# reading the real repo (the import-closure check, which has to).

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

INSTALLER="$REPO_ROOT/bin/install-kb-document-api"
PLIST_NAME="com.convivy.kb-document-api.plist"

# A `dscl` stub for --client-group's Directory Services resolution, prepended
# to PATH for every installer invocation below — never the host's real
# groups/GIDs, so these cases run the same on any machine. Fixture table:
# staff=20, everyone=12, localaccounts=61, admin=80 (the four refused
# groups) and one ordinary group, orient-group=501, standing in for Orient's
# own group. `-read` matches a name case-insensitively, same as real
# Directory Services (the exact property a literal shell `case` match
# missed); `-list ... PrimaryGroupID` enumerates the fixture table, same
# shape the installer scans to find a GID's canonical name.
_DSCL_STUB_DIR=$(mktemp -d)
cat > "$_DSCL_STUB_DIR/dscl" <<'EOF'
#!/bin/bash
if [ "$1" = "." ] && [ "$2" = "-read" ] && [ "$4" = "PrimaryGroupID" ]; then
    name=${3#/Groups/}
    lower=$(printf '%s' "$name" | tr 'A-Z' 'a-z')
    case "$lower" in
        staff) echo "PrimaryGroupID: 20"; exit 0 ;;
        everyone) echo "PrimaryGroupID: 12"; exit 0 ;;
        localaccounts) echo "PrimaryGroupID: 61"; exit 0 ;;
        admin) echo "PrimaryGroupID: 80"; exit 0 ;;
        orient-group) echo "PrimaryGroupID: 501"; exit 0 ;;
        *) echo "dscl stub: no such record /Groups/$name" >&2; exit 1 ;;
    esac
elif [ "$1" = "." ] && [ "$2" = "-list" ] && [ "$3" = "/Groups" ] && [ "$4" = "PrimaryGroupID" ]; then
    echo "staff 20"
    echo "everyone 12"
    echo "localaccounts 61"
    echo "admin 80"
    echo "orient-group 501"
    exit 0
else
    echo "dscl stub: unhandled invocation: $*" >&2
    exit 1
fi
EOF
chmod +x "$_DSCL_STUB_DIR/dscl"
PATH="$_DSCL_STUB_DIR:$PATH"
export PATH

_git_ident() { # <repo>
    git -C "$1" config user.email t@t
    git -C "$1" config user.name t
    git -C "$1" config commit.gpgsign false
}

# Build a fixture repo with exactly the files the installer needs, committed
# to a branch literally named "main". The plist is the REAL template from
# this checkout, not a hand-copy, so a change to the real file is what this
# suite exercises. kb_writes.py is a stub: the installer's own archive list
# is what is under test here, not kb_writes's real behaviour (test_kb_writes.py
# and test_kb_document_api.py already cover that).
_seed_repo() { # <path> <kb-document-api body> -> commits on main
    local repo=$1 body=$2
    mkdir -p "$repo/bin" "$repo/lib/agent-platform" "$repo/launchd"
    git -C "$repo" init -q
    git -C "$repo" symbolic-ref HEAD refs/heads/main
    _git_ident "$repo"
    printf '%s\n' "$body" > "$repo/bin/kb-document-api"
    chmod +x "$repo/bin/kb-document-api"
    echo "# kb_writes stub" > "$repo/lib/agent-platform/kb_writes.py"
    cp "$REPO_ROOT/launchd/$PLIST_NAME" "$repo/launchd/$PLIST_NAME"
    git -C "$repo" add -A
    git -C "$repo" commit -qm seed
}

setup() { # -> echoes fake HOME, with $HOME/src-repo seeded on main
    local home
    home=$(mktemp -d)
    _seed_repo "$home/src-repo" "#!/usr/bin/env python3
print('v1')"
    echo "$home"
}

DEPLOY="/.local/deploy/kb-document-api"
CLIENT_GROUP="orient-group"

# --- 1. a fresh install from a ref deploys the code, pins an interpreter,
#        records the deployed commit, and renders the plist -----------------
H=$(setup)
rc=0
HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$CLIENT_GROUP" \
    >"$H/out.log" 2>&1 || rc=$?
assert_rc 0 "$rc" "a fresh install exits 0"

assert_eq "1" "$(test -f "$H$DEPLOY/bin/kb-document-api" && echo 1 || echo 0)" \
    "the service script is deployed"
assert_eq "0" "$(test -L "$H$DEPLOY/bin/kb-document-api" && echo 1 || echo 0)" \
    "the deployed script is a real copy, not a symlink (rule 2)"
assert_contains "$(cat "$H$DEPLOY/bin/kb-document-api")" "print('v1')" \
    "the deployed script is main's committed content"
assert_eq "1" "$(test -f "$H$DEPLOY/lib/agent-platform/kb_writes.py" && echo 1 || echo 0)" \
    "kb_writes.py travels with the service script"
assert_eq "1" "$(test -x "$H$DEPLOY/venv/bin/python3" && echo 1 || echo 0)" \
    "a pinned interpreter is built inside the deploy area (rule 4)"

sha_main=$(git -C "$H/src-repo" rev-parse main)
assert_contains "$(cat "$H$DEPLOY/DEPLOYED_COMMIT")" "$sha_main" \
    "DEPLOYED_COMMIT names the commit actually installed"

plist_live="$H/Library/LaunchAgents/$PLIST_NAME"
assert_eq "1" "$(test -f "$plist_live" && echo 1 || echo 0)" \
    "the plist is copied into LaunchAgents"
assert_eq "0" "$(test -L "$plist_live" && echo 1 || echo 0)" \
    "the copied plist is a real file, not a symlink (rule 8)"

installed_plist=$(cat "$plist_live")
case "$installed_plist" in
    *"__HOME__"*)
        _FAIL=$((_FAIL + 1))
        echo "  FAIL: installed plist still carries the __HOME__ placeholder: not rendered" ;;
    *) _PASS=$((_PASS + 1));;
esac
assert_contains "$installed_plist" "$H/.local/deploy/kb-document-api/venv/bin/python3" \
    "__HOME__ is rendered to this fake HOME"
assert_contains "$installed_plist" "--socket=/var/db/convivy-kb-documents/kb-documents.sock" \
    "the plist supplies the plan's Decision 1 socket path explicitly"

# --- the printed output names root commands for BOTH job shapes the plan
#     names, and runs no sudo and loads/unloads/kickstarts nothing itself ----
out=$(cat "$H/out.log")
assert_contains "$out" "sudo mkdir -p /var/db/convivy-kb-documents" \
    "prints the root command to create the socket directory"
assert_contains "$out" "sudo chown $(id -un):$CLIENT_GROUP /var/db/convivy-kb-documents" \
    "...chowned to the running account and the given --client-group"
assert_contains "$out" "sudo chmod 2750 /var/db/convivy-kb-documents" \
    "...mode 2750"
assert_contains "$out" "Shape A" "names the per-user LaunchAgent shape"
assert_contains "$out" "launchctl bootstrap \"gui/\$(id -u)\" \"$plist_live\"" \
    "...with the real bootstrap command for the plist this run installed"
assert_contains "$out" "Shape B" "names the LaunchDaemon shape"
assert_contains "$out" "sudo launchctl bootstrap system" \
    "...with a system-domain bootstrap command"
case "$out" in
    *"Nothing was loaded, unloaded, or kickstarted"*) _PASS=$((_PASS + 1));;
    *) _FAIL=$((_FAIL + 1)); echo "  FAIL: output does not say nothing was loaded/unloaded/kickstarted";;
esac

daemon_plist="$H$DEPLOY/com.convivy.kb-document-api.daemon-example.plist"
assert_contains "$out" "$daemon_plist" \
    "the printed Shape B instructions name the staged daemon-example plist"
assert_eq "1" "$(test -f "$daemon_plist" && echo 1 || echo 0)" \
    "the daemon-example plist is actually staged where the output says"

python3 -c "
import plistlib, sys
with open(sys.argv[1], 'rb') as f:
    data = plistlib.load(f)
assert data.get('UserName') == sys.argv[2], data.get('UserName')
assert data.get('GroupName') == sys.argv[3], data.get('GroupName')
assert data.get('Umask') == 23, data.get('Umask')  # 027 octal
" "$daemon_plist" "$(id -un)" "$CLIENT_GROUP"
assert_rc 0 "$?" "the daemon-example plist is valid XML with UserName/GroupName/Umask 027 set"
rm -rf "$H"

# --- 2. re-installing atomically replaces the prior release, with no
#        leftover staging directory (rule 2/6/7's atomic-swap idiom) --------
H=$(setup)
HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$CLIENT_GROUP" >/dev/null 2>&1
echo "print('v2')" > "$H/src-repo/bin/kb-document-api"
git -C "$H/src-repo" commit -qam "v2"

HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$CLIENT_GROUP" \
    >"$H/out.log" 2>&1
rc=$?
assert_rc 0 "$rc" "re-installing over an existing deploy area succeeds"
assert_contains "$(cat "$H$DEPLOY/bin/kb-document-api")" "print('v2')" \
    "the re-install replaces the deployed content — an atomic swap, not a merge"
leftovers=$(find "$H/.local/deploy" -maxdepth 1 -name 'kb-document-api.*' 2>/dev/null)
assert_eq "" "$leftovers" \
    "no .new/.old staging directory survives a completed install"
rm -rf "$H"

# --- 3. --status reports the deployed commit, with no side effects ----------
H=$(setup)
HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$CLIENT_GROUP" >/dev/null 2>&1
before=$(find "$H$DEPLOY" | sort)

out=$(HOME="$H" bash "$INSTALLER" --status 2>&1)
rc=$?
assert_rc 0 "$rc" "--status exits 0 once something is deployed"
sha_main=$(git -C "$H/src-repo" rev-parse main)
assert_contains "$out" "$sha_main" "--status names the deployed commit"

after=$(find "$H$DEPLOY" | sort)
assert_eq "$before" "$after" "--status makes no change to the deploy area"
rm -rf "$H"

out=$(HOME=$(mktemp -d) "$INSTALLER" --status 2>&1); rc=$?
assert_rc 1 "$rc" "--status before anything is deployed exits 1"
assert_contains "$out" "nothing deployed yet" "and it says why"

# --- 4. a missing --client-group is refused, before any other work ----------
H=$(setup)
out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" 2>&1); rc=$?
assert_rc 2 "$rc" "no --client-group at all: refused"
assert_contains "$out" "--client-group is required" "and it says why"
assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
    "nothing is deployed when --client-group is missing"

# --- 5. --client-group=staff (every macOS account's default group) is
#        refused by name, never accepted as a real install target ----------
out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group=staff 2>&1); rc=$?
assert_rc 1 "$rc" "--client-group=staff is refused"
assert_contains "$out" "REFUSING" "and the refusal names itself"
assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
    "nothing is deployed when --client-group=staff is refused"

# everyone, localaccounts and admin are refused by the same mechanism (plan
# Decision 1 names all four) — checked here too, since the code path is one
# `case` arm whose other branches would otherwise go untested.
for bad_group in everyone localaccounts admin; do
    out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$bad_group" 2>&1); rc=$?
    assert_rc 1 "$rc" "--client-group=$bad_group is refused"
    assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
        "nothing is deployed when --client-group=$bad_group is refused"
done

# --- 5b. the SAME four groups are refused under a bypass spelling: staff's
#         own numeric GID, and a differently-cased name. Refusing by the
#         resolved GID rather than the literal string is what closes both. --
out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group=20 2>&1); rc=$?
assert_rc 1 "$rc" "--client-group=20 (staff's own GID) is refused"
assert_contains "$out" "REFUSING" "and the refusal names itself"
assert_contains "$out" "staff" "...naming staff as the group that GID resolves to"
assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
    "nothing is deployed when --client-group=20 is refused"

out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group=Staff 2>&1); rc=$?
assert_rc 1 "$rc" "--client-group=Staff (a case variant) is refused"
assert_contains "$out" "REFUSING" "and the refusal names itself"
assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
    "nothing is deployed when --client-group=Staff is refused"

# --- 5c. a group that resolves to no record at all is refused, distinctly
#         from the staff/everyone/localaccounts/admin refusal -------------
out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group=no-such-group 2>&1); rc=$?
assert_rc 1 "$rc" "--client-group=no-such-group is refused"
assert_contains "$out" "does not resolve to any" "and it says the group does not resolve"
assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
    "nothing is deployed when --client-group names no real group"

# --- 5c-bis. the same four groups are refused under a LEADING-ZERO GID — the
#         exact bypass round 2's reviewers found: the reverse dscl lookup
#         compares numerically ("020" == "20"), but round 2's refusal
#         compared the operator's unnormalized text against a literal `case`
#         pattern, so "020" resolved to staff and was never refused. -------
for bad_gid in 020 012 061 080; do
    out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$bad_gid" 2>&1); rc=$?
    assert_rc 1 "$rc" "--client-group=$bad_gid (a leading-zero GID) is refused"
    assert_contains "$out" "REFUSING" "and the refusal names itself"
    assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
        "nothing is deployed when --client-group=$bad_gid is refused"
done

# --- 5c-ter. a value typed in a numeric FORM but not a bare non-negative
#         integer (a leading sign, an embedded space) is refused BEFORE any
#         dscl lookup runs, rather than falling through to a name lookup on
#         text nobody typed as a name. --------------------------------------
for malformed in "+20" " 20"; do
    out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$malformed" 2>&1); rc=$?
    assert_rc 2 "$rc" "--client-group=$malformed is refused"
    assert_contains "$out" "is not a valid" "and it says why, before any lookup"
    assert_eq "0" "$(test -d "$H$DEPLOY" && echo 1 || echo 0)" \
        "nothing is deployed when --client-group=$malformed is refused"
done
rm -rf "$H"

# --- 5d. a VALID group given by its numeric GID installs, and renders under
#         its canonical name everywhere — the printed chown command and the
#         daemon-example plist's GroupName — never the bare digits typed on
#         the command line. ---------------------------------------------
H=$(setup)
out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group=501 2>&1); rc=$?
assert_rc 0 "$rc" "--client-group=501 (orient-group's own GID) installs"
assert_contains "$out" "sudo chown $(id -un):orient-group /var/db/convivy-kb-documents" \
    "the printed chown command uses the canonical group NAME, not the GID typed"
daemon_plist_501="$H$DEPLOY/com.convivy.kb-document-api.daemon-example.plist"
python3 -c "
import plistlib, sys
with open(sys.argv[1], 'rb') as f:
    data = plistlib.load(f)
assert data.get('GroupName') == 'orient-group', data.get('GroupName')
" "$daemon_plist_501"
assert_rc 0 "$?" "the daemon-example plist's GroupName is the canonical name, not the GID"
rm -rf "$H"

# --- 5e. a valid group given as a LEADING-ZERO GID ("0501") is accepted and
#         renders under its canonical name with GID 501 — "0501" is all
#         digits, so it takes the GID path (never the name path, where a
#         leading zero would just be an ordinary character), and the GID
#         path strips the leading zero with a forced-base-10 arithmetic
#         read, the same normalization the refusal path (5c-bis) depends on. --
H=$(setup)
out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group=0501 2>&1); rc=$?
assert_rc 0 "$rc" "--client-group=0501 (a leading-zero GID for orient-group) installs"
assert_contains "$out" "sudo chown $(id -un):orient-group /var/db/convivy-kb-documents" \
    "the printed chown command uses the canonical group NAME, not the leading-zero GID typed"
daemon_plist_0501="$H$DEPLOY/com.convivy.kb-document-api.daemon-example.plist"
python3 -c "
import plistlib, sys
with open(sys.argv[1], 'rb') as f:
    data = plistlib.load(f)
assert data.get('GroupName') == 'orient-group', data.get('GroupName')
" "$daemon_plist_0501"
assert_rc 0 "$?" "the daemon-example plist's GroupName is the canonical name, not the leading-zero GID"
rm -rf "$H"

# --- 6. a drifted live plist is never overwritten without --force, and IS
#        overwritten with --force (ARCH-342 idiom, mirrors install.sh phase 4
#        and install-run-register-api) ---------------------------------------
H=$(setup)
HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$CLIENT_GROUP" >/dev/null 2>&1

plist_live="$H/Library/LaunchAgents/$PLIST_NAME"
echo "DRIFTED-BY-HAND" > "$plist_live"

out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$CLIENT_GROUP" 2>&1)
rc=$?
assert_rc 0 "$rc" "install still succeeds when the live plist has drifted"
assert_contains "$out" "NOT overwritten" "and it says the drifted plist was not overwritten"
assert_eq "DRIFTED-BY-HAND" "$(cat "$plist_live")" \
    "the drifted live plist survives a re-install without --force"

out=$(HOME="$H" bash "$INSTALLER" --repo="$H/src-repo" --client-group="$CLIENT_GROUP" \
    --force 2>&1)
rc=$?
assert_rc 0 "$rc" "install with --force exits 0"
assert_contains "$(cat "$plist_live")" "<key>KeepAlive</key>" \
    "--force overwrites the drifted plist with the rendered template"
rm -rf "$H"

# --- 7. the installer's git-archive module list covers the transitive
#        import closure reachable from bin/kb-document-api ------------------
# Same shape as tests/bash/test_install_run_register_api.sh:357-470 (the
# ARCH-082-class check that the archive list and the real import graph never
# drift apart), run against the REAL repo tree rather than a fixture: a
# fixture's imports are whatever this file wrote, not a fact about
# bin/kb-document-api. kb_writes.py imports nothing else under
# lib/agent-platform/ (confirmed: it is stdlib-only), so the computed closure
# here is exactly {kb_writes} — a one-module closure is still the real
# answer, not a degenerate case this check should special-case away.
closure_stderr=$(mktemp)
closure_json=$(python3 - "$REPO_ROOT" <<'PYEOF' 2>"$closure_stderr"
import ast
import json
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
entry = repo_root / "bin" / "kb-document-api"
lib_dir = repo_root / "lib" / "agent-platform"
installer = repo_root / "bin" / "install-kb-document-api"

local_modules = {p.stem for p in lib_dir.glob("*.py")}


class _RequiredImportCollector(ast.NodeVisitor):
    """Same shape as install-run-register-api's own checker: imports guarded
    by a try/except are optional-by-design in this codebase and are not
    counted as part of the required closure."""

    def __init__(self):
        self.names = set()

    def visit_Try(self, node):
        pass  # do not descend — imports guarded by try/except are optional

    def visit_Import(self, node):
        for alias in node.names:
            self.names.add(alias.name.split(".")[0])

    def visit_ImportFrom(self, node):
        if node.module:
            self.names.add(node.module.split(".")[0])


def local_imports(path):
    tree = ast.parse(path.read_text(), filename=str(path))
    collector = _RequiredImportCollector()
    collector.visit(tree)
    return collector.names & local_modules


closure = set()
frontier = local_imports(entry)
while frontier:
    mod = frontier.pop()
    if mod in closure:
        continue
    closure.add(mod)
    frontier |= local_imports(lib_dir / f"{mod}.py") - closure

archived = set()
for line in installer.read_text().splitlines():
    stripped = line.strip()
    if stripped.startswith("#"):
        continue
    stripped = stripped.rstrip("\\").strip()
    if stripped.startswith("lib/agent-platform/") and stripped.endswith(".py"):
        archived.add(stripped[len("lib/agent-platform/"):-len(".py")])

missing = sorted(closure - archived)
print(json.dumps({"missing": missing, "closure": sorted(closure)}))
PYEOF
)
closure_rc=$?
assert_eq "0" "$closure_rc" \
    "the import-closure python3 step exits 0 (a crash here must not read as 'no missing modules')"
if [ "$closure_rc" -ne 0 ]; then
    echo "  closure step stderr:"
    sed 's/^/    /' "$closure_stderr"
fi
rm -f "$closure_stderr"

extract_stderr=$(mktemp)
extraction=$(printf '%s' "$closure_json" | python3 -c '
import json, sys
data = json.load(sys.stdin)
print(" ".join(data["missing"]))
print(len(data["closure"]))
print("yes" if "kb_writes" in data["closure"] else "no")
' 2>"$extract_stderr")
extract_rc=$?
assert_eq "0" "$extract_rc" \
    "the missing-modules extraction python3 step exits 0 (a crash here must not read as 'no missing modules')"
if [ "$extract_rc" -ne 0 ]; then
    echo "  extraction step stderr:"
    sed 's/^/    /' "$extract_stderr"
fi
rm -f "$extract_stderr"

missing=$(printf '%s\n' "$extraction" | sed -n '1p')
closure_size=$(printf '%s\n' "$extraction" | sed -n '2p')
closure_has_kb_writes=$(printf '%s\n' "$extraction" | sed -n '3p')

# A crashed step above produces an empty $closure_json/$extraction, which would
# make $missing empty too — the exact "both sides go blank" failure mode this
# scenario exists to catch. Assert the closure is non-empty and contains the
# one module the service certainly imports, so that shape can never read as a pass.
assert_eq "1" "$([ "$closure_size" -gt 0 ] 2>/dev/null && echo 1 || echo 0)" \
    "the computed import closure is non-empty"
assert_eq "yes" "$closure_has_kb_writes" \
    "the computed import closure contains 'kb_writes', which bin/kb-document-api certainly imports"

assert_eq "" "$missing" \
    "every module in bin/kb-document-api's transitive import closure is in the installer's archive list"

# --- 8. a socket created in a directory carrying a DIFFERENT group gets that
#        group and mode 0660 (plan Decision 1/5 — "I could not test that a
#        new socket inherits its directory's group... the sandbox refused
#        bind with EPERM"; this runs the real mechanism, never a
#        socket.socketpair() stand-in, because the property under test is
#        filesystem inheritance, which only a real bind() exercises). Drives
#        the real bin/kb-document-api, not a stub — this is the one place in
#        this suite that is also the mechanism the live proof (platform/
#        specs/kb-document-api-plan, Decision 6) independently re-checks on
#        the production machine. -------------------------------------------
_primary_group=$(id -gn)
_secondary_group=""
for g in $(id -Gn); do
    if [ "$g" != "$_primary_group" ]; then
        _secondary_group=$g
        break
    fi
done

if [ -z "$_secondary_group" ]; then
    echo "  SKIPPED: scenario 8 (no secondary group on this account to prove inheritance against)"
else
    sockdir=$(mktemp -d)
    chgrp "$_secondary_group" "$sockdir" 2>/dev/null
    chmod 2750 "$sockdir"
    sockpath="$sockdir/kb-documents.sock"
    srv_log=$(mktemp)

    python3 "$REPO_ROOT/bin/kb-document-api" --socket="$sockpath" >"$srv_log" 2>&1 &
    srv_pid=$!

    waited=0
    while [ ! -S "$sockpath" ] && kill -0 "$srv_pid" 2>/dev/null && [ "$waited" -lt 50 ]; do
        sleep 0.1
        waited=$((waited + 1))
    done

    if [ -S "$sockpath" ]; then
        sock_group=$(stat -f '%Sg' "$sockpath" 2>/dev/null || stat -c '%G' "$sockpath" 2>/dev/null)
        sock_mode=$(stat -f '%Lp' "$sockpath" 2>/dev/null || stat -c '%a' "$sockpath" 2>/dev/null)
        assert_eq "$_secondary_group" "$sock_group" \
            "a socket bound in a directory carrying a different group inherits that group"
        assert_eq "660" "$sock_mode" \
            "...and is mode 0660 (the service's own umask 0117 bind + chmod 0660)"

        kill -TERM "$srv_pid" 2>/dev/null
        waited=0
        while kill -0 "$srv_pid" 2>/dev/null && [ "$waited" -lt 30 ]; do
            sleep 0.1
            waited=$((waited + 1))
        done
        assert_eq "0" "$(kill -0 "$srv_pid" 2>/dev/null && echo 1 || echo 0)" \
            "the service exits on SIGTERM"
        assert_eq "0" "$(test -e "$sockpath" && echo 1 || echo 0)" \
            "...and removes the socket file on the way out"
    else
        kill "$srv_pid" 2>/dev/null
        wait "$srv_pid" 2>/dev/null
        if grep -qi "operation not permitted" "$srv_log"; then
            echo "  SANDBOX: this run's sandbox refuses bind() on a Unix socket (EPERM) —"
            echo "    confirmed in the plan itself (platform/specs/kb-document-api-plan,"
            echo "    Decision 5/6: \"the sandbox refused bind in its session\"). Scenario 8"
            echo "    cannot run here; it runs in CI and is re-proven by the live proof on"
            echo "    the production machine (plan Decision 6, step 1)."
        else
            _FAIL=$((_FAIL + 1))
            echo "  FAIL: the service exited before binding its socket, for a reason other"
            echo "    than the known sandbox bind restriction:"
            sed 's/^/      /' "$srv_log"
        fi
    fi
    rm -rf "$sockdir"
    rm -f "$srv_log"
fi

echo "  $_PASS passed, $_FAIL failed"
[ "$_FAIL" -eq 0 ]
