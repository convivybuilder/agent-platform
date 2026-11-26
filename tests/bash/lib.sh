#!/bin/bash
# tests/bash/lib.sh — tiny assertion + sourcing helpers for the bash test
# foundation (substrate ARCH-098). Sourced by each test_*.sh.
#
# MUST run under /bin/bash, which is 3.2.57 on both macOS CI runners and the
# deployment mini. Homebrew/Linux bash is 5.x and would NOT exercise the 3.2
# constraints whose violation (declare -A) silently killed an overnight in
# ARCH-082 — so this is the only place that class of bug is caught.

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
_BASH_TEST_MOCKS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/mocks
_PASS=0
_FAIL=0

# NO BASH TEST WRITES THE LIVE RUN RECORDS, whether run from run.sh or on its own.
# The launchers resolve run records through builder_root.data_root(), so
# a test file run standalone needs a data root as well. run.sh's export wins.
: "${BUILDER_ROOT:=$(mktemp -d)}"
export BUILDER_ROOT

# Every bash test that reaches `knowledge.py` through a subprocess (any python3
# call that imports agent_policy or knowledge, directly or transitively) gets a
# synthetic operator config, never this machine's real
# $HOME/.config/convivy/operator.json. `knowledge.py` reads it at MODULE IMPORT
# TIME to build ALLOWED_AUDIENCE/NON_AGENT_AUDIENCE, and raises
# OperatorConfigError, fail-closed by design (CQ·428), when the file is
# missing — which it always is on the CI runner, and on any machine with no
# $HOME/.config/convivy. Same keys and values as tests/conftest.py's synthetic
# operator.json, so both harnesses read the same fixture shape.
_BASH_TEST_OPERATOR_CONFIG_DIR=$(mktemp -d)
CONVIVY_OPERATOR_CONFIG="$_BASH_TEST_OPERATOR_CONFIG_DIR/operator.json"
cat > "$CONVIVY_OPERATOR_CONFIG" <<'JSON'
{
  "excluded_crews": ["private-a", "private-b", "private-c", "private-d",
                      "private-e", "private-f", "private-g"],
  "operator_marker": "operator",
  "roster_crew": "operator-crew",
  "apps_crew": "operator-crew-apps",
  "github_login": "operator-login",
  "tailnet_host": "tailnet.example"
}
JSON
export CONVIVY_OPERATOR_CONFIG

# NO BASH TEST MAY REACH THE HOST'S REAL LAUNCHD THROUGH A BARE `launchctl`
# CALL. This stub is a PATH prepend, so it covers only `launchctl` invoked by
# bare command name; a call by absolute path (`/bin/launchctl`, as
# bin/arch129-remeasure:67 makes) is not intercepted by anything here.
# `gui/$(id -u)/<label>` addresses the actual per-user launchd domain no
# matter what HOME a test sandboxes, so an unstubbed `launchctl print`/
# `kickstart` inside code under test finds and can restart a REAL daemon —
# measured 2026-09-13:
# install-agent-platform-shared's own suite SIGTERMed the live
# com.convivy.knowledge-watcher roughly 200 times in an hour, because its
# production-deploy-area guard was comparing paths derived from the sandboxed
# HOME to each other rather than checking what launchd actually had loaded.
#
# Prepended to PATH at source time, because this must cover a test that runs
# an installer as a SUBPROCESS (`sh "$INSTALLER" ...`), not only code sourced
# into this shell. `print`
# reports nothing (as launchd does for a label that isn't loaded); kickstart,
# bootout, bootstrap, stop and kill refuse loudly rather than silently
# no-opping, so a test exercising one of those paths fails visibly instead of
# passing by accident. A test that needs its own launchctl behaviour (to
# exercise a restart path, say) prepends its own stub directory afterward —
# PATH search order gives the later, more specific one priority.
_BASH_TEST_LAUNCHCTL_STUB_DIR=$(mktemp -d)
LAUNCHCTL_STUB_LOG="$_BASH_TEST_LAUNCHCTL_STUB_DIR/launchctl.log"
export LAUNCHCTL_STUB_LOG
cat > "$_BASH_TEST_LAUNCHCTL_STUB_DIR/launchctl" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "${LAUNCHCTL_STUB_LOG:-/dev/null}"
case "$1" in
    print)
        exit 1
        ;;
    kickstart|bootout|bootstrap|stop|kill)
        echo "launchctl stub (tests/bash/lib.sh): refusing to $1 against the host's real launchd — this is the bash test suite, not production ($*)" >&2
        exit 1
        ;;
    *)
        exit 0
        ;;
esac
STUB
chmod +x "$_BASH_TEST_LAUNCHCTL_STUB_DIR/launchctl"
PATH="$_BASH_TEST_LAUNCHCTL_STUB_DIR:$PATH"
export PATH

# co_root_config <fake-home> [<registry-json>]: write a session-agent.env naming
# <fake-home>/Convivy as the machine's root and print its path, for `co
# --root-config`. co's root is builder_root.root(), which ignores HOME, so a test
# that fakes HOME for co's crews must also point the root there, explicitly, the
# one way root() can be moved.
#
# The second argument also writes PROJECTS_REGISTRY=<that path> — the seam
# bin/co reads at every site that resolves the crew registry, so a test
# needing a private or sonnet-tier crew can hand it a fixture instead
# (write_private_registry below writes one, or a test builds its own JSON).
# OMITTED, this writes an empty-but-valid `{}` registry of its own under
# <fake-home> instead of leaving PROJECTS_REGISTRY unset: co has no file to
# fall back to any more (CQ-565 — the operator's own config/projects.json is
# gone), and an unset PROJECTS_JSON reaches the Library, which a test run has
# neither the network nor the credential for. `{}` names no crew at all,
# matching the registry-independent "nothing is registered" behaviour most
# callers of this helper already rely on.
co_root_config() {
    mkdir -p "$1/Convivy"
    local registry=${2:-}
    if [ -z "$registry" ]; then
        registry="$1/empty-projects-registry.json"
        printf '{}' > "$registry"
    fi
    {
        printf 'CREWS_ROOT=%s\n' "$1/Convivy"
        printf 'PROJECTS_REGISTRY=%s\n' "$registry"
    } > "$1/session-agent.env"
    printf '%s\n' "$1/session-agent.env"
}

# co_link_real_lib <fake-home> -> prints the redirected model-providers record
# path. Wires <fake-home>/Convivy/agent-platform/lib/agent-platform so bin/co's
# gateway model lane (-m deepseek|kimi|gpt5), which execs
# "$_co_crews_root/agent-platform/lib/agent-platform/..." helpers by that
# absolute path under a fake CREWS_ROOT, finds the REAL model-gate code it
# exists to prove — but a STUB gateway-vkey, never the real one: the real one
# reads this machine's actual Keychain or credential file, which a hermetic
# test has neither of, and a test that symlinked it in would see every `-m
# deepseek` call fail for that unrelated reason, on EITHER side of the gate.
# The stub always succeeds with a synthetic key, so a request the gate does
# not refuse reaches `claude` for real.
#
# model_providers.py's `_RECORD_PATH` has no environment override, by design
# (the module's own docstring: a session cannot point the check at a record it
# wrote itself), so a plain symlink would read THIS MACHINE'S REAL
# /opt/builder/config/model-providers — a refusal test built on that symlink
# passes only while that file happens to be absent on the host running it, and
# starts reading real, live enablement state the moment the operator runs
# `model-provider enable` there (the exact next step E34's build plan schedules
# after this slice). A COPY with that one line rewritten, under this fixture's
# own <fake-home>, is the only way a test moves it — the same idiom
# `model_provider_copy` (tests/bash/test_model_provider.sh) uses for
# sbin/model-provider's `RECORD=` and `co_launch_config_copy` uses for bin/co's
# own launch-config path. The rewrite is checked rather than trusted: if a
# later rename of `_RECORD_PATH` ever made the pattern match nothing, the copy
# would silently keep reading the real path and this test would start failing
# on exactly the host state it exists to be independent of — so an unmatched
# rewrite fails loudly here instead.
#
# model-gate ALSO has to be a COPY here, not a symlink, with no content
# change: CPython resolves sys.path[0] — where `import model_providers`
# looks first — against the SYMLINK'S REAL TARGET directory, not the
# directory the symlink sits in, so a symlinked model-gate would still
# import the real lib/agent-platform's model_providers.py, bypassing the
# rewritten copy beside it entirely regardless of what that copy says
# (verified: a symlinked model-gate kept reading the real
# /opt/builder/config/model-providers after the rewrite above). Copying it
# unmodified puts it in the fake dir for real, so sys.path[0] is the fake
# dir and `import model_providers` finds the rewritten copy right beside it.
co_link_real_lib() { # <fake-home>
    local dir="$1/Convivy/agent-platform/lib/agent-platform"
    local record_path="$1/model-providers-record"
    mkdir -p "$dir"
    cp "$REPO_ROOT/lib/agent-platform/model-gate" "$dir/model-gate"
    chmod +x "$dir/model-gate"
    cp "$REPO_ROOT/lib/agent-platform/model_providers.py" "$dir/model_providers.py"
    sed -i.bak "s#^_RECORD_PATH = .*#_RECORD_PATH = Path(\"$record_path\")#" \
        "$dir/model_providers.py"
    rm -f "$dir/model_providers.py.bak"
    if ! grep -qF "_RECORD_PATH = Path(\"$record_path\")" "$dir/model_providers.py"; then
        echo "co_link_real_lib: the _RECORD_PATH rewrite matched nothing in the" \
             "model_providers.py copy — it would silently fall back to reading" \
             "this machine's real /opt/builder/config/model-providers" >&2
        exit 1
    fi
    if [ ! -e "$dir/gateway-vkey" ]; then
        cat > "$dir/gateway-vkey" <<'EOF'
#!/bin/sh
printf 'synthetic-virtual-key\n'
EOF
        chmod +x "$dir/gateway-vkey"
    fi
    printf '%s\n' "$record_path"
}

# write_private_registry <path> <slug> <display>: a registry naming exactly one
# active, `private: true` crew, for a test that exercises bin/co's private-crew
# wall (`_co_private_crew`, the transport wall at platform/decisions/0043) without
# touching the operator's own checked-in config/projects.json or the real crew
# slug registered there. Paired with co_root_config's PROJECTS_REGISTRY argument.
write_private_registry() { # <path> <slug> <display>
    cat > "$1" <<JSON
{
  "$2": {
    "class": "project", "display": "$3", "owner": "convivy",
    "home_dir": "<root>/$2", "dirs": [], "crew": "$2",
    "lifecycle": "active", "products": [], "repos": ["$2"],
    "aliases": [], "kb": "local", "private": true
  }
}
JSON
}

# write_walled_off_registry <path> <slug> <display> [<style_id> <accent> <label>]:
# a registry naming exactly one active, `walled_off: true` crew
# (platform/decisions/0100), for a test that exercises bin/co's walled-off gate
# without touching the operator's own live registry or crew. Paired with
# co_root_config's PROJECTS_REGISTRY argument, the same seam write_private_registry
# above uses. <style_id> defaults to <slug>; <accent> defaults to the periwinkle
# "#7b61ff" every unstyled call of the ask-era branch used to hardcode; <label>
# defaults to absent, so `_apply_co_style` falls back to <style_id> itself.
write_walled_off_registry() { # <path> <slug> <display> [<style_id> <accent> <label>]
    local style_id=${4:-$2} accent=${5:-#7b61ff}
    local label_line=""
    [ -n "${6:-}" ] && label_line="\"co_label\": \"$6\","
    cat > "$1" <<JSON
{
  "$2": {
    "class": "project", "display": "$3", "owner": "convivy",
    "home_dir": "<root>/$2", "dirs": [], "crew": "$2",
    "lifecycle": "active", "products": [], "repos": ["$2"],
    "aliases": [], "kb": "local", "walled_off": true,
    "co_style_id": "$style_id", $label_line "co_accent": "$accent"
  }
}
JSON
}

# write_kb_sync_stub <stubbin>: an `agentctl` for `co -r`'s knowledge refresh.
#
# `co` no longer fetches for itself: `_co_pull_knowledge` runs `agentctl kb sync`,
# which authenticates as the convivy-library App. A fixture that puts <stubbin>
# first on PATH and has no stub would run the REAL agentctl against the real
# machine's knowledge checkout and index, so every test that drives `co -r` past
# a crew branch calls this. The stub honours only `kb sync`, and refuses anything
# else so a stray call fails loudly rather than answering.
#
# It works on $HOME/Convivy/knowledge (the fixtures' fake HOME, which
# co_root_config makes the machine's root) through the `git` on PATH, so a spy git
# still sees the fetch and merge, unless AGENTCTL_STUB_GIT names another git.
# KB_SYNC_MODE picks the outcome, mirroring the three `cmd_kb_sync` has:
#   ok (default)  fetch, fast-forward, exit 0
#   offline       "fetch failed (likely offline)" on stderr, exit 0, nothing moved
#   refused       "refused — cannot obtain the convivy-library App identity", exit 1
#   unverified    "STILL INCONSISTENT after a full reconcile" on stderr, exit 2
#                 (the real one exits 2 whether or not a fast-forward preceded it)
# A checkout that will not fast-forward exits 1, as `kb sync` does. Each call is
# appended to AGENTCTL_LOG when that names a file.
write_kb_sync_stub() { # <stubbin>
    cat > "$1/agentctl" <<'EOF'
#!/bin/bash
if [ "$1 $2" != "kb sync" ]; then
    echo "agentctl stub: only 'kb sync' is stubbed, got: $*" >&2
    exit 99
fi
[ -n "${AGENTCTL_LOG:-}" ] && echo "agentctl $*" >> "$AGENTCTL_LOG"
git=${AGENTCTL_STUB_GIT:-git}
kb="$HOME/Convivy/knowledge"
case "${KB_SYNC_MODE:-ok}" in
    offline)
        echo "kb sync: fetch failed (likely offline) — index left as-is" >&2
        exit 0 ;;
    refused)
        echo "kb sync: refused — cannot obtain the convivy-library App identity — stub. The index is left as-is; it does not fall back to a personal credential." >&2
        exit 1 ;;
    unverified)
        echo "kb sync: STILL INCONSISTENT after a full reconcile — 1 missing, 0 extra, 0 stale. This is a real defect, not drift." >&2
        exit 2 ;;
esac
"$git" -C "$kb" fetch -q origin main:refs/remotes/origin/main || exit 1
if ! "$git" -C "$kb" merge -q --ff-only origin/main; then
    echo "kb sync: fast-forward REFUSED — the checkout has diverged or has uncommitted edits." >&2
    exit 1
fi
echo "kb sync: up to date, verified"
EOF
    chmod +x "$1/agentctl"
}

# co_launch_config_copy <dest-dir> <config-path> <trusted-uid> -> prints the
# path of a bin/co copy with _co_launch_config_path and
# _co_launch_config_trusted_uid rewritten to <config-path> and <trusted-uid>.
# THE ONLY WAY A TEST CAN MOVE EITHER CONSTANT — real bin/co takes neither
# from the environment or the command line (the security review: an override
# would let a session point co at a file it wrote). Every test exercising
# CO_PERMISSION_MODE/CO_REMOTE_CONTROL or the ownership checks around them
# runs THIS COPY, never the real bin/co, which keeps pointing at
# /usr/local/etc/convivy/co-launch.env and uid 0
# (test_co_launch_config_constants.sh pins that).
co_launch_config_copy() { # <dest-dir> <config-path> <trusted-uid>
    local dest=$1 config_path=$2 trusted_uid=$3
    local copy="$dest/co"
    mkdir -p "$dest"
    cp "$REPO_ROOT/bin/co" "$copy"
    sed -i.bak "s#^_co_launch_config_path=.*#_co_launch_config_path=$config_path#" "$copy"
    sed -i.bak "s/^_co_launch_config_trusted_uid=.*/_co_launch_config_trusted_uid=$trusted_uid/" "$copy"
    rm -f "$copy.bak"
    chmod +x "$copy"
    # co resolves `${0:A:h}/builder-root` (its own real directory, never
    # PATH) — this copy needs builder-root beside it, the same way the real
    # bin/co does. A SYMLINK, not a copy: builder-root resolves its own lib/
    # import path from `Path(__file__).resolve()`, which follows a symlink
    # back to the real bin/builder-root, landing on the real repo's lib/
    # agent-platform; a copy would resolve to this fixture directory instead.
    [ -e "$dest/builder-root" ] || ln -s "$REPO_ROOT/bin/builder-root" "$dest/builder-root"
    # co also resolves `${0:A:h}/../lib/agent-platform` directly (the
    # walled-off-crew check, the Sonnet-tier read, the private-crew wall) —
    # <dest>/../lib must exist for the SAME reason builder-root does.
    [ -e "$dest/../lib" ] || ln -s "$REPO_ROOT/lib" "$dest/../lib"
    printf '%s\n' "$copy"
}

# co_launch_config_user_fixture <dir> <content>: writes <dir>/co-launch.env
# with <content>, owned by this test process's own uid by construction — no
# chown, no root. Pairs with a co copy whose _co_launch_config_trusted_uid is
# rewritten to `id -u` (co_launch_config_copy's third argument): bin/co's
# ownership check accepts uid 0 OR the trusted uid, so a fixture this test
# itself owns is accepted, with every real ancestor above it (root-owned,
# the production shape) passing through the uid-0 arm.
#
# <dir> must be a FRESH directory this call creates (never an existing one a
# test still needs under its own ownership) — a plain `mktemp -d` result,
# NEVER anywhere under /tmp: on macOS /tmp is a symlink to /private/tmp,
# mode 1777, and the check's ancestor walk follows it (zsh's zstat resolves
# the symlink the same as stat(2) does), so a fixture path that passes
# through /tmp would refuse on that bit no matter who owns the leaf. A
# plain `mktemp -d` result does not: confirmed by walking zsh's own zstat up
# from one on this machine, which lands under the per-user Darwin temp
# directory (/var/folders/.../T, outside /tmp entirely) with root- or
# user-owned 0755/0700 directories the whole way up.
co_launch_config_user_fixture() { # <dir> <content>
    local dir=$1 content=$2
    mkdir -p "$dir"
    printf '%s' "$content" > "$dir/co-launch.env"
}

assert_eq() { # <expected> <actual> <msg>
    if [ "$1" = "$2" ]; then
        _PASS=$((_PASS + 1))
    else
        _FAIL=$((_FAIL + 1))
        echo "  FAIL: $3"
        echo "        expected: [$1]"
        echo "        actual:   [$2]"
    fi
}

assert_rc() { assert_eq "$1" "$2" "$3"; } # <expected_rc> <actual_rc> <msg>

assert_contains() { # <haystack> <needle> <msg>
    case "$1" in
        *"$2"*)
            _PASS=$((_PASS + 1))
            ;;
        *)
            _FAIL=$((_FAIL + 1))
            echo "  FAIL: $3"
            echo "        looked for: [$2]"
            echo "        in:         [$1]"
            ;;
    esac
}

finish() {
    echo "  $_PASS passed, $_FAIL failed"
    [ "$_FAIL" -eq 0 ]
}
