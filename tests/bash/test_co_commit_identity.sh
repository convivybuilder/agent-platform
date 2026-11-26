#!/bin/bash
# Tests for bin/co exporting GIT_AUTHOR_NAME/EMAIL and GIT_COMMITTER_NAME/EMAIL
# before it execs claude (E10 S7, platform/specs/github-credential-seam — the
# operator's 2026-10-17 ruling: one identity, `<crew>-co`, for every crew's own
# commits, paired with the same no-reply address slice S8 already gives a
# dispatched run's commit).
#
# `co` is zsh; bash invoking it here is how a login shell will.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

CO="$REPO_ROOT/bin/co"
# The real email literal `github_app.RUN_COMMIT_EMAIL` names — read here once
# so an assertion below can compare against it without hardcoding a second
# copy that could drift from the source of truth.
RUN_COMMIT_EMAIL=$(PYTHONPATH="$REPO_ROOT/lib/agent-platform" python3 -c \
    'import github_app; print(github_app.RUN_COMMIT_EMAIL, end="")')

setup() { # -> echoes fake HOME
    local home
    home=$(mktemp -d)
    mkdir -p "$home/stubbin"
    mkdir -p "$home/Convivy/agent-platform/.claude/agents"
    : > "$home/Convivy/agent-platform/.claude/agents/scout.md"
    ( cd "$home/Convivy/agent-platform" && git init -q . )
    mkdir -p "$home/Convivy/library/.claude/agents"
    : > "$home/Convivy/library/.claude/agents/scout.md"
    ( cd "$home/Convivy/library" && git init -q . )
    mkdir -p "$home/Convivy/LEDGER/.claude/agents"
    : > "$home/Convivy/LEDGER/.claude/agents/scout.md"
    ( cd "$home/Convivy/LEDGER" && git init -q . )
    mkdir -p "$home/Convivy/brand-new-thing"
    ( cd "$home/Convivy/brand-new-thing" && git init -q . )
    cat > "$home/stubbin/claude" <<'EOF'
#!/bin/bash
printf 'AUTHOR_NAME=%s\n' "${GIT_AUTHOR_NAME-unset}" > "$CLAUDE_ENV_LOG"
printf 'AUTHOR_EMAIL=%s\n' "${GIT_AUTHOR_EMAIL-unset}" >> "$CLAUDE_ENV_LOG"
printf 'COMMITTER_NAME=%s\n' "${GIT_COMMITTER_NAME-unset}" >> "$CLAUDE_ENV_LOG"
printf 'COMMITTER_EMAIL=%s\n' "${GIT_COMMITTER_EMAIL-unset}" >> "$CLAUDE_ENV_LOG"
exit 0
EOF
    chmod +x "$home/stubbin/claude"
    cat > "$home/stubbin/knowledge-ctx" <<'EOF'
#!/bin/bash
exit "${KX_STATUS:-0}"
EOF
    chmod +x "$home/stubbin/knowledge-ctx"
    echo "$home"
}

# run_co_in <home> <dir> [env assignments...] -> fills env_log
# Unsets GIT_AUTHOR_NAME/EMAIL and GIT_COMMITTER_NAME/EMAIL first: whatever
# shell runs this test suite may already carry its own commit identity (a
# dispatched run's own, say), and co's export is conditional — it never
# clears a value it did not set — so a test for the "no override" case must
# start from a clean slate, the same shape a real interactive shell's
# environment has by default.
run_co_in() { # <home> <rel> [env assignments...]
    local home=$1 rel=$2; shift 2
    env_log=$(mktemp)
    ( cd "$home/$rel" && unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL \
          GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL && \
      HOME="$home" PATH="$home/stubbin:$PATH" \
      CLAUDE_ENV_LOG="$env_log" "$@" /bin/zsh "$CO" \
      --root-config "$(co_root_config "$home" "$REPO_ROOT/tests/fixtures/rich_registry.json")" \
      >/dev/null 2>&1 )
}

H=$(setup)

echo "== agent-platform's crew (bosun) commits as bosun-co =="
run_co_in "$H" "Convivy/agent-platform"
assert_eq "AUTHOR_NAME=bosun-co" "$(sed -n 1p "$env_log")" \
    "GIT_AUTHOR_NAME is the crew's own slug + -co"
assert_eq "AUTHOR_EMAIL=$RUN_COMMIT_EMAIL" "$(sed -n 2p "$env_log")" \
    "GIT_AUTHOR_EMAIL is the same no-reply address a dispatched run's commit carries"
assert_eq "COMMITTER_NAME=bosun-co" "$(sed -n 3p "$env_log")" \
    "GIT_COMMITTER_NAME matches GIT_AUTHOR_NAME"
assert_eq "COMMITTER_EMAIL=$RUN_COMMIT_EMAIL" "$(sed -n 4p "$env_log")" \
    "GIT_COMMITTER_EMAIL matches GIT_AUTHOR_EMAIL"
rm -f "$env_log"

echo "== the library crew commits as library-co =="
run_co_in "$H" "Convivy/library"
assert_eq "AUTHOR_NAME=library-co" "$(sed -n 1p "$env_log")" \
    "a second crew gets its own slug, not a hardcoded one"
rm -f "$env_log"

echo "== a PRIVATE crew's launch still carries its own commit identity =="
run_co_in "$H" "Convivy/LEDGER"
assert_eq "AUTHOR_NAME=ledger-co" "$(sed -n 1p "$env_log")" \
    "the private crew's own launch still exports a commit identity"
assert_eq "AUTHOR_EMAIL=$RUN_COMMIT_EMAIL" "$(sed -n 2p "$env_log")" \
    "the private crew's commit identity carries the same no-reply address"
rm -f "$env_log"

echo "== a directory with no registered crew slug leaves git identity untouched =="
# knowledge-ctx exits 42, reaching Deck's New Project path — the generic tail
# with no individuated agent at all, the same way test_co_session_name.sh
# reaches it.
run_co_in "$H" "Convivy/brand-new-thing" env KX_STATUS=42
assert_eq "AUTHOR_NAME=unset" "$(sed -n 1p "$env_log")" \
    "no registered crew slug -> no GIT_AUTHOR_NAME override"
assert_eq "AUTHOR_EMAIL=unset" "$(sed -n 2p "$env_log")" \
    "no registered crew slug -> no GIT_AUTHOR_EMAIL override"
assert_eq "COMMITTER_NAME=unset" "$(sed -n 3p "$env_log")" \
    "no registered crew slug -> no GIT_COMMITTER_NAME override"
assert_eq "COMMITTER_EMAIL=unset" "$(sed -n 4p "$env_log")" \
    "no registered crew slug -> no GIT_COMMITTER_EMAIL override"
rm -f "$env_log"

rm -rf "$H"

echo "  $_PASS passed, $_FAIL failed"
[ "$_FAIL" -eq 0 ]
