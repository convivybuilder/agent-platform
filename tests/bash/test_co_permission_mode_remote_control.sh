#!/bin/bash
# Tests for CO_PERMISSION_MODE / CO_REMOTE_CONTROL (the security review,
# round 2): the install-chosen permission mode and remote-control setting
# bin/co reads from the root-owned /usr/local/etc/convivy/co-launch.env —
# never session-agent.env, which on the three-account install lives in the
# agents account's own home and so is writable by the very sessions this
# setting governs — and the ownership/mode/ACL checks on that file and its
# ancestors. Also covers the launch record it writes for each launch.
#
# Every case here runs a COPY of bin/co (tests/bash/lib.sh's
# co_launch_config_copy), with _co_launch_config_path pointed at a fixture
# and _co_launch_config_trusted_uid rewritten — the only way a test can move
# either; the real bin/co takes neither from the environment or the command
# line. test_co_launch_config_constants.sh pins the real file's two values so
# a copy can never drift into them.
#
# The ownership check accepts an owner of uid 0 OR the trusted-uid constant
# (in the shipped bin/co the constant is 0, so production still accepts only
# uid 0 — test_co_launch_config_constants.sh pins that). A case that needs co
# to ACCEPT the file rewrites the trusted uid to this test's own uid
# (co_launch_config_copy's third argument) and writes the fixture with
# tests/bash/lib.sh's co_launch_config_user_fixture, which this test process
# owns outright — no root, no sudo. A case that REFUSES (wrong group/other
# bit, an owner that is neither 0 nor the trusted uid, a writable ancestor)
# needs no fixture of a particular owner: the refusal fires at the very
# first thing checked (the file itself, or its immediate parent), before the
# walk ever reaches a real ancestor this test did not create.
#
# Driven through the generic tail (a brand-new, unrecognized-but-git
# directory) rather than any product branch: it is the shortest path to
# `_co_exec_claude` that needs no KB pull and no individuated agent, and
# every branch funnels through the same `_co_permission_mode` /
# `_co_remote_control_args` decided once, high in the script, so this
# coverage generalizes. test_co_rollover_permission_mode.sh covers the
# rollover-successor fallback specifically.
#
# `co` is zsh (excluded from the ARCH-082 bash-3.2 contract by lint.sh's
# shebang filter); bash invoking it here is exactly how a login shell will.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

MY_UID=$(id -u)

# Fake HOME with a stub bin/ on PATH ahead of the real one, and one target
# directory under Convivy — a real (if minimal) git repo, so `co`'s crew
# name (`_co_launch_crew`, the generic tail's own directory-basename naming)
# is "brandnew" rather than empty, which is what every other co fixture
# that initializes a repo relies on too (test_co_rollover_permission_mode.sh's
# `finch`, among others). <home> is itself a plain `mktemp -d` result, so
# its own real ancestors are already root-owned with a safe mode the whole
# way up (the shape /usr/local/etc has in production) — a case that needs a
# trusted-owned fixture only has to fix <home> itself, never anything above it.
setup() { # -> echoes fake HOME
    local home
    home=$(mktemp -d)
    mkdir -p "$home/Convivy/brandnew" "$home/stubbin"
    ( cd "$home/Convivy/brandnew" && git init -q . )

    cat > "$home/stubbin/claude" <<'EOF'
#!/bin/bash
printf '%s\n' "$@" > "$CLAUDE_CALL_LOG"
exit 0
EOF
    chmod +x "$home/stubbin/claude"

    cat > "$home/stubbin/knowledge-ctx" <<'EOF'
#!/bin/bash
exit "${MOCK_KC_EXIT:-42}"
EOF
    chmod +x "$home/stubbin/knowledge-ctx"

    echo "$home"
}

# run_co <home> <co-launch-config-path> <trusted-uid> [co-args...] -> sets
# RC, CLAUDE_ARGS, STDERR. <co-launch-config-path> names a file that may or
# may not exist; <trusted-uid> is baked into this call's own copy of bin/co.
run_co() {
    local home=$1 config_path=$2 trusted_uid=$3; shift 3
    local call_log stderr_log co_copy
    call_log=$(mktemp); stderr_log=$(mktemp)
    co_copy=$(co_launch_config_copy "$home/stubbin" "$config_path" "$trusted_uid")
    ( cd "$home/Convivy/brandnew" && \
      HOME="$home" PATH="$home/stubbin:$PATH" CLAUDE_CALL_LOG="$call_log" \
      MOCK_KC_EXIT=42 /bin/zsh "$co_copy" --root-config "$(co_root_config "$home")" "$@" \
      >/dev/null 2>"$stderr_log" )
    RC=$?
    CLAUDE_ARGS=$(cat "$call_log")
    STDERR=$(cat "$stderr_log")
    rm -f "$call_log" "$stderr_log"
}

# The stub records one argv element per line.
_permission_mode_value() { # <argv-log-text> -> echoes the value following --permission-mode
    printf '%s\n' "$1" | awk '$0=="--permission-mode"{getline; print; exit}'
}
_has_remote_control() { # <argv-log-text> -> 1 or 0
    printf '%s\n' "$1" | grep -qx -- '--remote-control' && echo 1 || echo 0
}

echo "== no file at all: auto, no --remote-control (fails against main, which read session-agent.env) =="

H=$(setup)
run_co "$H" "$H/no-such-co-launch.env" "$MY_UID"
assert_rc 0 "$RC" "no file: co exits 0"
assert_eq "auto" "$(_permission_mode_value "$CLAUDE_ARGS")" \
    "no file: --permission-mode auto"
assert_eq "0" "$(_has_remote_control "$CLAUDE_ARGS")" \
    "no file: no --remote-control"
rm -rf "$H"

echo "== a valid file owned by this test's own uid gives its values (every mode, both remote-control values) =="

for case in "auto off" "default off" "acceptEdits off" "bypassPermissions on"; do
    mode=${case% *}; rc=${case#* }
    H=$(setup)
    config_dir=$(mktemp -d)
    co_launch_config_user_fixture "$config_dir" "CO_PERMISSION_MODE=$mode
CO_REMOTE_CONTROL=$rc
"
    run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
    assert_rc 0 "$RC" "$mode+$rc (trusted file): co exits 0"
    assert_eq "$mode" "$(_permission_mode_value "$CLAUDE_ARGS")" \
        "$mode+$rc (trusted file): --permission-mode $mode"
    assert_eq "$([ "$rc" = on ] && echo 1 || echo 0)" "$(_has_remote_control "$CLAUDE_ARGS")" \
        "$mode+$rc (trusted file): --remote-control is $rc"
    rm -rf "$H" "$config_dir"
done

echo "== an invalid CO_PERMISSION_MODE on an otherwise-trusted file refuses the launch and names the key =="

H=$(setup)
config_dir=$(mktemp -d)
co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=not-a-real-mode\n'
run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
    "invalid CO_PERMISSION_MODE: co exits nonzero"
assert_contains "$STDERR" "CO_PERMISSION_MODE" \
    "invalid CO_PERMISSION_MODE: the key is named on stderr"
assert_contains "$STDERR" "auto, default, acceptEdits, bypassPermissions" \
    "invalid CO_PERMISSION_MODE: the allowed values are named on stderr"
assert_eq "" "$CLAUDE_ARGS" \
    "invalid CO_PERMISSION_MODE: claude is never launched"
rm -rf "$H" "$config_dir"

echo "== an invalid CO_REMOTE_CONTROL on an otherwise-trusted file refuses the launch and names the key =="

H=$(setup)
config_dir=$(mktemp -d)
co_launch_config_user_fixture "$config_dir" $'CO_REMOTE_CONTROL=sideways\n'
run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
    "invalid CO_REMOTE_CONTROL: co exits nonzero"
assert_contains "$STDERR" "CO_REMOTE_CONTROL" \
    "invalid CO_REMOTE_CONTROL: the key is named on stderr"
assert_contains "$STDERR" "on, off" \
    "invalid CO_REMOTE_CONTROL: the allowed values are named on stderr"
assert_eq "" "$CLAUDE_ARGS" \
    "invalid CO_REMOTE_CONTROL: claude is never launched"
rm -rf "$H" "$config_dir"

echo "== owned by the trusted uid, group not 0, no group-write bit: accepted (the check reads no group) =="

H=$(setup)
config_dir=$(mktemp -d)
co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=default\nCO_REMOTE_CONTROL=off\n'
chgrp "$(id -g)" "$config_dir/co-launch.env" 2>/dev/null
chmod 644 "$config_dir/co-launch.env"
run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
assert_rc 0 "$RC" "trusted owner, non-0 group, no group-write bit: co exits 0"
assert_eq "default" "$(_permission_mode_value "$CLAUDE_ARGS")" \
    "trusted owner, non-0 group, no group-write bit: accepted"
rm -rf "$H" "$config_dir"

echo "== the launch record reads back the crew, mode and remote-control setting =="

H=$(setup)
RECORD_ROOT=$(mktemp -d)
config_dir=$(mktemp -d)
co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=acceptEdits\nCO_REMOTE_CONTROL=on\n'
co_copy=$(co_launch_config_copy "$H/stubbin" "$config_dir/co-launch.env" "$MY_UID")
call_log=$(mktemp)
( cd "$H/Convivy/brandnew" && HOME="$H" PATH="$H/stubbin:$PATH" \
  BUILDER_ROOT="$RECORD_ROOT" CLAUDE_CALL_LOG="$call_log" MOCK_KC_EXIT=42 \
  /bin/zsh "$co_copy" --root-config "$(co_root_config "$H")" >/dev/null 2>&1 )
RC=$?
assert_rc 0 "$RC" "launch record: co exits 0"
record_file=$(find "$RECORD_ROOT/agent-runs" -type f -name 'co-launch-*.json' 2>/dev/null | head -1)
assert_eq "1" "$([ -n "$record_file" ] && echo 1 || echo 0)" \
    "launch record: a record file was written under the data root"
if [ -n "$record_file" ]; then
    crew_val=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['crew'])" "$record_file")
    mode_val=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['permission_mode'])" "$record_file")
    rc_val=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['remote_control'])" "$record_file")
    assert_eq "brandnew" "$crew_val" "launch record: crew is the directory's name"
    assert_eq "acceptEdits" "$mode_val" "launch record: permission_mode is the configured mode"
    assert_eq "on" "$rc_val" "launch record: remote_control is the configured setting"
fi
rm -f "$call_log"
rm -rf "$H" "$RECORD_ROOT" "$config_dir"

echo "== a file writable by group refuses, names the path, and prints the fix line =="

H=$(setup)
config_dir=$(mktemp -d)
mkdir -p "$config_dir"
printf 'CO_PERMISSION_MODE=bypassPermissions\n' > "$config_dir/co-launch.env"
chmod 664 "$config_dir/co-launch.env"
run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
    "group-writable file: co exits nonzero"
assert_contains "$STDERR" "$config_dir/co-launch.env" \
    "group-writable file: the path is named"
assert_contains "$STDERR" "group-writable" \
    "group-writable file: the check is named"
assert_contains "$STDERR" "make $config_dir/co-launch.env owned by root" \
    "group-writable file: the fix line is printed"
assert_eq "" "$CLAUDE_ARGS" "group-writable file: claude is never launched"
rm -rf "$H" "$config_dir"

echo "== a file writable by other refuses, names the path, and prints the fix line =="

H=$(setup)
config_dir=$(mktemp -d)
mkdir -p "$config_dir"
printf 'CO_PERMISSION_MODE=bypassPermissions\n' > "$config_dir/co-launch.env"
chmod 646 "$config_dir/co-launch.env"
run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
    "other-writable file: co exits nonzero"
assert_contains "$STDERR" "$config_dir/co-launch.env" \
    "other-writable file: the path is named"
assert_contains "$STDERR" "other-writable" \
    "other-writable file: the check is named"
assert_contains "$STDERR" "make $config_dir/co-launch.env owned by root" \
    "other-writable file: the fix line is printed"
assert_eq "" "$CLAUDE_ARGS" "other-writable file: claude is never launched"
rm -rf "$H" "$config_dir"

echo "== a file owned by an untrusted uid refuses, names the path, and prints the fix line =="

H=$(setup)
config_dir=$(mktemp -d)
mkdir -p "$config_dir"
printf 'CO_PERMISSION_MODE=bypassPermissions\n' > "$config_dir/co-launch.env"
chmod 644 "$config_dir/co-launch.env"
# The check now accepts an owner of uid 0 OR the trusted uid, so a genuine
# refusal needs an owner that is NEITHER — a trusted uid of 0 alone would
# just collapse the two accepted values into one. This fixture's owner is
# this test process's own uid (unavoidable, without root), which already
# differs from 0 whenever the suite does not run as root; pick a trusted uid
# one above it so it differs from both. Running the suite as root (MY_UID=0)
# is the one case where the fixture's real owner IS 0 by construction — there
# this test has root itself, so it chowns the file away first (no sudo
# needed) to still exercise a genuine neither-nor refusal.
owner_uid=$MY_UID
untrusted_target=$((MY_UID + 1))
if [ "$MY_UID" = "0" ]; then
    owner_uid=99998
    chown "$owner_uid" "$config_dir/co-launch.env"
    untrusted_target=99999
fi
run_co "$H" "$config_dir/co-launch.env" "$untrusted_target"
assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
    "untrusted owner: co exits nonzero"
assert_contains "$STDERR" "$config_dir/co-launch.env" \
    "untrusted owner: the path is named"
assert_contains "$STDERR" "owned by uid $owner_uid, not the trusted uid $untrusted_target" \
    "untrusted owner: the check is named"
assert_contains "$STDERR" "make $config_dir/co-launch.env owned by root" \
    "untrusted owner: the fix line is printed"
assert_eq "" "$CLAUDE_ARGS" "untrusted owner: claude is never launched"
rm -rf "$H" "$config_dir"

echo "== a writable ancestor directory refuses, names the path, and prints the fix line =="

H=$(setup)
config_dir=$(mktemp -d)
mkdir -p "$config_dir/ancestor"
printf 'CO_PERMISSION_MODE=bypassPermissions\n' > "$config_dir/ancestor/co-launch.env"
chmod 644 "$config_dir/ancestor/co-launch.env"
chmod 777 "$config_dir/ancestor"
run_co "$H" "$config_dir/ancestor/co-launch.env" "$MY_UID"
assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
    "writable ancestor directory: co exits nonzero"
assert_contains "$STDERR" "$config_dir/ancestor" \
    "writable ancestor directory: the path is named"
assert_contains "$STDERR" "writable" \
    "writable ancestor directory: the check is named"
assert_contains "$STDERR" "make $config_dir/ancestor owned by root" \
    "writable ancestor directory: the fix line is printed"
assert_eq "" "$CLAUDE_ARGS" "writable ancestor directory: claude is never launched"
rm -rf "$H" "$config_dir"

echo "== ACL checks (round 1 revise — the append/chown/directory-right class the substring-only check missed) =="

case "$OSTYPE" in
    darwin*)

        for right in append chown delete write writeattr writeextattr writesecurity; do
            H=$(setup)
            config_dir=$(mktemp -d)
            co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=bypassPermissions\n'
            chmod +a "everyone allow $right" "$config_dir/co-launch.env"
            run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
            assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
                "ACL allow $right on the file: co exits nonzero"
            assert_contains "$STDERR" "$config_dir/co-launch.env" \
                "ACL allow $right on the file: the path is named"
            assert_contains "$STDERR" "ACL-writable" \
                "ACL allow $right on the file: the check is named"
            assert_eq "" "$CLAUDE_ARGS" "ACL allow $right on the file: claude is never launched"
            rm -rf "$H" "$config_dir"
        done

        for right in add_file add_subdirectory delete_child; do
            H=$(setup)
            config_dir=$(mktemp -d)
            co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=bypassPermissions\n'
            chmod +a "everyone allow $right" "$config_dir"
            run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
            assert_eq "1" "$([ "$RC" -ne 0 ] && echo 1 || echo 0)" \
                "ACL allow $right on the parent directory: co exits nonzero"
            assert_contains "$STDERR" "$config_dir" \
                "ACL allow $right on the parent directory: the path is named"
            assert_contains "$STDERR" "ACL-writable" \
                "ACL allow $right on the parent directory: the check is named"
            assert_eq "" "$CLAUDE_ARGS" "ACL allow $right on the parent directory: claude is never launched"
            rm -rf "$H" "$config_dir"
        done

        H=$(setup)
        config_dir=$(mktemp -d)
        co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=bypassPermissions\n'
        chmod +a "everyone allow read,readattr,readextattr,readsecurity,list,search,execute" \
            "$config_dir/co-launch.env"
        run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
        assert_rc 0 "$RC" "ACL allow read-only rights on the file: co exits 0"
        assert_eq "bypassPermissions" "$(_permission_mode_value "$CLAUDE_ARGS")" \
            "ACL allow read-only rights on the file: accepted"
        rm -rf "$H" "$config_dir"

        H=$(setup)
        config_dir=$(mktemp -d)
        co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=bypassPermissions\n'
        chmod +a "everyone deny write" "$config_dir/co-launch.env"
        run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
        assert_rc 0 "$RC" "ACL deny write on the file: co exits 0 (a deny entry is harmless)"
        assert_eq "bypassPermissions" "$(_permission_mode_value "$CLAUDE_ARGS")" \
            "ACL deny write on the file: accepted"
        rm -rf "$H" "$config_dir"

        # The inherited marker only appears on a child created after the
        # parent carries inherit flags, so the ACL is set on config_dir
        # BEFORE co_launch_config_user_fixture creates co-launch.env inside it.
        H=$(setup)
        config_dir=$(mktemp -d)
        chmod +a "everyone allow read,readattr,file_inherit,directory_inherit" "$config_dir"
        co_launch_config_user_fixture "$config_dir" $'CO_PERMISSION_MODE=bypassPermissions\n'
        run_co "$H" "$config_dir/co-launch.env" "$MY_UID"
        assert_rc 0 "$RC" "ACL inherited allow read,readattr on the file: co exits 0"
        assert_eq "bypassPermissions" "$(_permission_mode_value "$CLAUDE_ARGS")" \
            "ACL inherited allow read,readattr on the file: accepted"
        rm -rf "$H" "$config_dir"
        ;;
    *)
        echo "  SKIP: ACL checks need darwin (OSTYPE=$OSTYPE)"
        ;;
esac

echo "== ACL line parsing (round 2 revise — a multi-word ACL principal must never shift which field is read as kind/rights) =="

# acl_line_decision <ls -lde ACE line> -> the decision bin/co's own
# _co_launch_config_acl_line_decision gives for it ("ok" or "refused:<reason>").
# Extracts that function's own text out of the real bin/co with sed and runs
# it under zsh, so this exercises the actual parser, never a reimplementation
# that could drift from it. No real ACL is set here (chmod +a cannot produce a
# multi-word principal without a directory-service record) — these lines are
# the shape ls -lde would print for one, confirmed by hand against zsh's
# read -A/array-indexing semantics the same way round 2's reviewer did.
acl_line_func=$(sed -n '/^_co_launch_config_acl_line_decision()/,/^}/p' "$REPO_ROOT/bin/co")
acl_line_decision() { # <ACE line>
    zsh -c "$acl_line_func"'
_co_launch_config_acl_line_decision "$1"' _ "$1"
}

assert_eq "refused:write" \
    "$(acl_line_decision ' 0: example-group deny allow write,chown')" \
    "multi-word principal ending in the word deny, real ACE allow write,chown: refused (the fixed-offset parser in efe42f2ea reads this line's kind as deny and accepts it)"

assert_eq "ok" \
    "$(acl_line_decision ' 0: sample user allow deny write')" \
    "multi-word principal ending in the word allow, real ACE deny write: accepted"

assert_eq "refused:append" \
    "$(acl_line_decision ' 0: sample user inherited inherited allow append')" \
    "multi-word principal containing the word inherited, real ACE inherited allow append: refused"

assert_eq "ok" \
    "$(acl_line_decision ' 0: sample user deny allow read,readattr')" \
    "multi-word principal, real ACE allow read,readattr: accepted"

assert_eq "refused:unreadable" \
    "$(acl_line_decision ' 0: everyone')" \
    "too few fields: refused"

assert_eq "refused:unreadable" \
    "$(acl_line_decision ' 0: everyone maybe read')" \
    "second-to-last field neither allow nor deny: refused"

# Every existing single-word-principal ACL case still parses the same way.
assert_eq "ok" "$(acl_line_decision ' 0: group:everyone allow read')" \
    "single-word principal, allow read: accepted (unchanged)"
assert_eq "ok" "$(acl_line_decision ' 0: group:everyone inherited allow read,readattr')" \
    "single-word principal, inherited allow read,readattr: accepted (unchanged)"
assert_eq "refused:write" "$(acl_line_decision ' 0: group:everyone allow write')" \
    "single-word principal, allow write: refused (unchanged)"
assert_eq "ok" "$(acl_line_decision ' 0: group:everyone deny write')" \
    "single-word principal, deny write: accepted (unchanged)"

finish
