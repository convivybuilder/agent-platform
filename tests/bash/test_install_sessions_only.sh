#!/bin/bash
# tests/bash/test_install_sessions_only.sh — install.sh's sessions-only mode
# (E12·2 S6; platform/decisions/0092). A sessions-only install skips the
# model gateway: the host dispatches through the local Individuator and
# reaches the Keel over the forwarding socket. install.sh reads the same
# SESSIONS_ONLY key vault_plane.sessions_only() reads, through bin/sessions-
# only-mode (which calls builder_root.sessions_only_from_config — the one
# parser vault_plane._sessions_only_from_config also calls), and skips
# three things when it is set: the gateway pinned copy (phase 3), the gateway
# database provisioning (llm-gateway-run.sh --provision-db), and the
# com.convivy.llm-gateway plist (phase 4). Unset or 0 is a full install,
# unchanged. Any other value refuses before this script changes anything.
#
# Hermetic, like test_install_sh_deploy_pinned_plists.sh: a from-scratch
# $REPO/launchd/ and $REPO/gateway/ holding exactly what phases 3-4 read, the
# real lib/agent-platform/builder_root.py (stdlib-only, so no venv is needed
# to import it) behind bin/sessions-only-mode, and a stub llm-gateway-run.sh
# that records whether it ran
# instead of touching postgres. The run is expected to die on
# `$LOCAL_BIN/builder-root` (never created by this fixture) — strictly AFTER
# phase 4, so that failure is ignored here rather than asserted on.
#
# install.sh resolves SESSIONS_ONLY from $HOME/.config/convivy/session-agent.env
# (built from install.sh's own $HOME, not the real account's passwd entry —
# see install.sh's own comment on SESSIONS_ONLY_CONFIG), so faking HOME here
# isolates it the same way every other phase below is already tested, unlike
# builder_root.root() (test_install_still_todo_root.sh's comment).

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

# Same stub-venv seam the other install.sh fixtures use: phase 1 skips
# `python3.11 -m venv` (the dir already exists) and its `pip install` hits
# this no-op instead of the network.
_seed_stub_knowledge_venv() { # <home>
    mkdir -p "$1/.local/lib/knowledge/.venv/bin"
    printf '#!/bin/sh\nexit 0\n' > "$1/.local/lib/knowledge/.venv/bin/pip"
    chmod +x "$1/.local/lib/knowledge/.venv/bin/pip"
    printf '#!/bin/sh\necho stub-python3\n' > "$1/.local/lib/knowledge/.venv/bin/python3"
    chmod +x "$1/.local/lib/knowledge/.venv/bin/python3"
}

# A from-scratch $HOME/repo with: a stub lib/link-farm.sh (phase 2's next
# line, under set -e), bin/sessions-only-mode plus the real, stdlib-only
# lib/agent-platform/builder_root.py it imports, a synthetic gateway/
# (one .py, config.yaml, one provider fragment, and a stub llm-gateway-run.sh
# that logs its own invocation instead of touching postgres), and launchd/
# holding one ordinary plist plus a com.convivy.llm-gateway.plist (standing
# in for an operator's local copy of the .example — gitignored in the real
# tree, but install.sh's phase-4 glob does not care how it got there).
setup() { # -> echoes fake HOME, with $HOME/repo seeded
    local home
    home=$(mktemp -d)
    mkdir -p "$home/repo/launchd" "$home/repo/lib/agent-platform" \
        "$home/repo/gateway/providers" "$home/repo/bin" "$home/.config/convivy"
    cp "$REPO_ROOT/install.sh" "$home/repo/install.sh"
    cp "$REPO_ROOT/bin/sessions-only-mode" "$home/repo/bin/sessions-only-mode"
    cp "$REPO_ROOT/lib/agent-platform/builder_root.py" "$home/repo/lib/agent-platform/builder_root.py"
    printf '#!/bin/bash\nexit 0\n' > "$home/repo/lib/link-farm.sh"
    chmod +x "$home/repo/lib/link-farm.sh"
    printf 'def f():\n    pass\n' > "$home/repo/gateway/app.py"
    printf 'key: val\n' > "$home/repo/gateway/config.yaml"
    printf 'provider: x\n' > "$home/repo/gateway/providers/openai.yaml"
    printf '#!/bin/sh\necho "$@" >> "$(dirname "$0")/provision.log"\nexit 0\n' \
        > "$home/repo/gateway/llm-gateway-run.sh"
    chmod +x "$home/repo/gateway/llm-gateway-run.sh"
    printf '<plist>ordinary __HOME__</plist>\n' > "$home/repo/launchd/com.convivy.ordinary-sweep.plist"
    printf '<plist>gateway __HOME__</plist>\n' > "$home/repo/launchd/com.convivy.llm-gateway.plist"
    _seed_stub_knowledge_venv "$home"
    echo "$home"
}

# Runs install.sh from the fixture repo. The run is expected to die after
# phase 4 (on `$LOCAL_BIN/builder-root`, never created by this fixture) —
# that failure lands strictly AFTER the phases this suite is about, so it is
# deliberately ignored here rather than asserted on.
run_install() { # <home>
    HOME="$1" bash "$1/repo/install.sh" >"$1/out.log" 2>"$1/err.log"
    echo "$?"
}

GATEWAY_LIB_REL=".local/lib/llm-gateway"
LAUNCH_AGENTS_REL="Library/LaunchAgents"

# --- 1. SESSIONS_ONLY=1 skips all three gateway steps, and announces it -----
H=$(setup)
mkdir -p "$H/.config/convivy"
printf 'SESSIONS_ONLY=1\n' > "$H/.config/convivy/session-agent.env"
run_install "$H" >/dev/null

out=$(cat "$H/out.log")
assert_contains "$out" "Sessions-only install" \
    "the mode line announces sessions-only"
assert_contains "$out" "does not remove one already installed on this host" \
    "the mode line says this skips INSTALLING a gateway, not that one is absent"
assert_eq "0" "$(printf '%s' "$out" | grep -c 'no gateway')" \
    "the output never claims no gateway exists on the host (reviewer, PR #1267 round 1)"
assert_contains "$out" "Phase 3: gateway pinned copy — SKIPPED" \
    "phase 3 names itself skipped"
assert_eq "0" "$(test -e "$H/$GATEWAY_LIB_REL" && echo 1 || echo 0)" \
    "no gateway pinned copy directory is created at all"
assert_eq "0" "$(test -e "$H/$LAUNCH_AGENTS_REL/com.convivy.llm-gateway.plist" && echo 1 || echo 0)" \
    "the com.convivy.llm-gateway plist is never rendered"
assert_eq "1" "$(test -e "$H/$LAUNCH_AGENTS_REL/com.convivy.ordinary-sweep.plist" && echo 1 || echo 0)" \
    "an ordinary plist is still rendered, so the loop itself is not broken"
assert_contains "$out" "SKIPPED (sessions-only install" \
    "the plist loop names why com.convivy.llm-gateway.plist was skipped"
rm -rf "$H"

# --- 2. SESSIONS_ONLY unset (no session-agent.env at all): full install, ---
# ---    unchanged from today ------------------------------------------------
H=$(setup)
run_install "$H" >/dev/null

out=$(cat "$H/out.log")
assert_contains "$out" "Full install" \
    "the mode line announces a full install when the key is unset"
assert_eq "1" "$(test -d "$H/$GATEWAY_LIB_REL" && echo 1 || echo 0)" \
    "the gateway pinned copy directory is created"
assert_eq "1" "$(test -f "$H/$GATEWAY_LIB_REL/app.py" && echo 1 || echo 0)" \
    "a gateway .py file is pinned-copied"
assert_eq "1" "$(test -f "$H/$GATEWAY_LIB_REL/provision.log" && echo 1 || echo 0)" \
    "the gateway database provisioning step ran"
assert_contains "$(cat "$H/$GATEWAY_LIB_REL/provision.log" 2>/dev/null)" "--provision-db" \
    "...with --provision-db, as it always has"
assert_eq "1" "$(test -e "$H/$LAUNCH_AGENTS_REL/com.convivy.llm-gateway.plist" && echo 1 || echo 0)" \
    "the com.convivy.llm-gateway plist is rendered, as it always has been"
rm -rf "$H"

# --- 3. SESSIONS_ONLY=0 (explicit): the same full install as unset ---------
H=$(setup)
mkdir -p "$H/.config/convivy"
printf 'SESSIONS_ONLY=0\n' > "$H/.config/convivy/session-agent.env"
run_install "$H" >/dev/null

out=$(cat "$H/out.log")
assert_contains "$out" "Full install" \
    "the mode line announces a full install for SESSIONS_ONLY=0"
assert_eq "1" "$(test -f "$H/$GATEWAY_LIB_REL/provision.log" && echo 1 || echo 0)" \
    "the gateway database provisioning step still ran"
assert_eq "1" "$(test -e "$H/$LAUNCH_AGENTS_REL/com.convivy.llm-gateway.plist" && echo 1 || echo 0)" \
    "the com.convivy.llm-gateway plist is still rendered"
rm -rf "$H"

# --- 4. An unreadable SESSIONS_ONLY value refuses before anything changes --
H=$(setup)
mkdir -p "$H/.config/convivy"
printf 'SESSIONS_ONLY=banana\n' > "$H/.config/convivy/session-agent.env"
rc=$(run_install "$H")

assert_eq "1" "$rc" \
    "install.sh exits non-zero on an unreadable SESSIONS_ONLY value"
assert_eq "" "$(cat "$H/out.log")" \
    "nothing is printed on stdout — the refusal lands before the first phase's own announcement"
assert_contains "$(cat "$H/err.log")" "SESSIONS_ONLY" \
    "the refusal names the key"
assert_contains "$(cat "$H/err.log")" "banana" \
    "...and the value nobody can read"
assert_eq "0" "$(test -e "$H/.local/lib/knowledge/.venv/pyvenv.cfg" && echo 1 || echo 0)" \
    "phase 1 never ran — the stub venv dir from setup() is untouched, no real venv was created over it"
assert_eq "0" "$(test -d "$H/$GATEWAY_LIB_REL" && echo 1 || echo 0)" \
    "no gateway pinned copy directory exists"
assert_eq "0" "$(test -d "$H/$LAUNCH_AGENTS_REL" && echo 1 || echo 0)" \
    "no LaunchAgents directory exists — phase 4 never ran either"
rm -rf "$H"

# --- 5. Post-install "To deploy a GATEWAY change" text (reviewer, PR #1267 --
# ---    round 1): the fixture above cannot run install.sh this far — root()
# ---    is a trust anchor that reads the real passwd home, not $HOME
# ---    (test_install_still_todo_root.sh's own comment), so
# ---    `$LOCAL_BIN/builder-root --root` always fails first in this hermetic
# ---    harness. Checked on the source directly, the same way that test
# ---    checks the "Still TODO" section built from the same unreachable
# ---    $ROOT. ------------------------------------------------------------
echo "== the gateway-deploy instructions are gated the same way the credential/plist bullets are =="
section=$(awk '/^cat <<EOF$/,/^EOF$/' "$REPO_ROOT/install.sh")
assert_contains "$section" '${GATEWAY_DEPLOY_BLOCK}' \
    "the heredoc splices in the gated variable rather than a hardcoded gateway-deploy block"
assert_eq "0" "$(printf '%s\n' "$section" | grep -c 'To deploy a GATEWAY change')" \
    "the literal gateway-deploy text does not live in the always-printed heredoc"

gate=$(awk '/^# The "To deploy a GATEWAY change" block/,/^fi$/' "$REPO_ROOT/install.sh")
assert_contains "$gate" 'if [ "$SESSIONS_ONLY" = "1" ]; then' \
    "the block is gated on SESSIONS_ONLY"
assert_contains "$gate" 'GATEWAY_DEPLOY_BLOCK=""' \
    "SESSIONS_ONLY=1 empties the gateway-deploy block"
assert_contains "$gate" 'To deploy a GATEWAY change' \
    "the full-install branch keeps the gateway-deploy text"

finish
