#!/bin/bash
# tests/bash/test_install_sh_deploy_pinned_plists.sh — install.sh's phase-4
# launchd-plist render loop must never place a DEPLOY_PINNED_BINS service's
# plist (run-register-api, bosun-server, kb-document-api): each has its own
# installer (bin/install-run-register-api, bin/install-bosun-server,
# bin/install-kb-document-api), which copies its plist only after building
# that service's deploy area. A second, earlier copier in install.sh can land
# a plist before its program exists, and the next GUI login loads every
# plist in ~/Library/LaunchAgents (CQ·685): on 2026-11-11 this put
# com.convivy.kb-document-api.plist in place before its deploy area existed,
# and a WindowServer-triggered auto-login loaded it, failing 3,775 times at
# 10-second intervals; the same loop ran again on 2026-11-15.
#
# Hermetic, like test_install_sh_deploy_pinned_bins.sh: no git clone, no
# network pip install. A from-scratch $REPO/launchd/ holding exactly the
# plists this phase reads, plus a stub lib/link-farm.sh so phase 2 falls
# through to phase 3 (whose gateway globs are all `[[ -e "$src" ]] ||
# continue`-guarded against a nonexistent gateway/ dir) and phase 4. The run
# is then expected to die on `$LOCAL_BIN/builder-root` (not created, since no
# bin/ fixture is needed to reach phase 4) — strictly AFTER phase 4, so that
# failure is ignored here rather than asserted on.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

# Same stub-venv seam test_install_sh_deploy_pinned_bins.sh uses: phase 1
# skips `python3.11 -m venv` (the dir already exists) and both `pip install`
# calls hit this no-op instead of the network.
_seed_stub_knowledge_venv() { # <home>
    mkdir -p "$1/.local/lib/knowledge/.venv/bin"
    printf '#!/bin/sh\nexit 0\n' > "$1/.local/lib/knowledge/.venv/bin/pip"
    chmod +x "$1/.local/lib/knowledge/.venv/bin/pip"
    printf '#!/bin/sh\necho stub-python3\n' > "$1/.local/lib/knowledge/.venv/bin/python3"
    chmod +x "$1/.local/lib/knowledge/.venv/bin/python3"
}

# A from-scratch $HOME/repo with only what phases 1-4 read: a stub
# lib/link-farm.sh (phase 2's next line after the bin/ loop, under set -e),
# one ordinary plist alongside the three deploy-pinned ones, and
# bin/sessions-only-mode plus the real, stdlib-only lib/agent-platform/
# builder_root.py it imports — install.sh's sessions-only check (E12·2 S6)
# runs before phase 1 on every invocation now, and with no session-agent.env
# here it reads unset (a full install), exactly what this fixture always
# meant to exercise.
setup() { # -> echoes fake HOME, with $HOME/repo seeded
    local home
    home=$(mktemp -d)
    mkdir -p "$home/repo/launchd" "$home/repo/lib/agent-platform" "$home/repo/bin"
    cp "$REPO_ROOT/install.sh" "$home/repo/install.sh"
    cp "$REPO_ROOT/bin/sessions-only-mode" "$home/repo/bin/sessions-only-mode"
    cp "$REPO_ROOT/lib/agent-platform/builder_root.py" "$home/repo/lib/agent-platform/builder_root.py"
    printf '#!/bin/bash\nexit 0\n' > "$home/repo/lib/link-farm.sh"
    chmod +x "$home/repo/lib/link-farm.sh"
    printf '<plist>ordinary __HOME__</plist>\n' > "$home/repo/launchd/com.convivy.ordinary-sweep.plist"
    printf '<plist>run-register-api __HOME__</plist>\n' > "$home/repo/launchd/com.convivy.run-register-api.plist"
    printf '<plist>bosun-server __HOME__</plist>\n' > "$home/repo/launchd/com.convivy.bosun-server.plist"
    printf '<plist>kb-document-api __HOME__</plist>\n' > "$home/repo/launchd/com.convivy.kb-document-api.plist"
    _seed_stub_knowledge_venv "$home"
    echo "$home"
}

# Runs install.sh from the fixture repo. The run is expected to die after
# phase 4 (on `$LOCAL_BIN/builder-root`, never created by this fixture) —
# that failure lands strictly AFTER the plist phase this suite is about, so
# it is deliberately ignored here rather than asserted on.
run_install() { # <home>
    HOME="$1" bash "$1/repo/install.sh" >"$1/out.log" 2>&1 || true
}

# --- 1. a from-scratch install renders the ordinary plist, and renders ------
# ---    NONE of the three deploy-pinned plists -------------------------------
H=$(setup)
run_install "$H"

assert_eq "1" "$(test -f "$H/Library/LaunchAgents/com.convivy.ordinary-sweep.plist" && echo 1 || echo 0)" \
    "an ordinary plist is still rendered, so the loop itself is not broken"
assert_eq "0" "$(test -e "$H/Library/LaunchAgents/com.convivy.run-register-api.plist" && echo 1 || echo 0)" \
    "install.sh never renders com.convivy.run-register-api.plist — its own installer places it"
assert_eq "0" "$(test -e "$H/Library/LaunchAgents/com.convivy.bosun-server.plist" && echo 1 || echo 0)" \
    "install.sh never renders com.convivy.bosun-server.plist — its own installer places it"
assert_eq "0" "$(test -e "$H/Library/LaunchAgents/com.convivy.kb-document-api.plist" && echo 1 || echo 0)" \
    "install.sh never renders com.convivy.kb-document-api.plist — its own installer places it (CQ·685)"

out=$(cat "$H/out.log")
assert_contains "$out" "bin/install-run-register-api" \
    "the skip names the installer that places run-register-api's plist"
assert_contains "$out" "bin/install-bosun-server" \
    "the skip names the installer that places bosun-server's plist"
assert_contains "$out" "bin/install-kb-document-api" \
    "the skip names the installer that places kb-document-api's plist"
rm -rf "$H"

# --- 2. a deploy-pinned plist ALREADY placed by its own installer is left ---
# ---    untouched — install.sh must not remove or overwrite it --------------
H=$(setup)
mkdir -p "$H/Library/LaunchAgents"
printf 'already placed by bin/install-kb-document-api, not install.sh\n' \
    > "$H/Library/LaunchAgents/com.convivy.kb-document-api.plist"
before_sha=$(shasum "$H/Library/LaunchAgents/com.convivy.kb-document-api.plist")
run_install "$H"
after_sha=$(shasum "$H/Library/LaunchAgents/com.convivy.kb-document-api.plist")

assert_eq "$before_sha" "$after_sha" \
    "a deploy-pinned plist already placed by its own installer is byte-for-byte untouched"
rm -rf "$H"

finish
