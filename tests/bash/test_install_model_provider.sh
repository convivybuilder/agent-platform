#!/bin/bash
# sbin/install-model-provider.sh — only the root refusal is exercised for
# real, the same scope sbin/install-sshd-watchdog.sh's own (untested)
# install step has: the happy path chowns to root:wheel and writes under
# /opt/builder, which needs real root privilege this suite does not have
# and must not fake for a write (the sudo-stub idiom used elsewhere in this
# suite only fakes `id`, never an actual chown/mkdir under a real root
# path).

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

INSTALLER="$REPO_ROOT/sbin/install-model-provider.sh"

# PORTABLE FINGERPRINT, GNU-first/BSD-second, same shape as
# test_install_agent_platform_shared.sh's _venv_marker_mtime: GNU's `-c` is an
# unambiguous format read (unlike `-f`, which means --file-system under GNU
# and prints a bogus multi-line dump instead of erroring), so a macOS stat's
# "illegal option -- c" failure (nonzero rc, empty stdout) is what sends this
# on to the BSD `-f` form below. "absent" stands in for a path that does not
# exist, so a before/after comparison also catches the installer creating it.
# Both stat forms report mtime to the second, so two distinct writes inside
# the same wall-clock second would fingerprint identically.
# Empty output means the path EXISTS but neither stat form could be read —
# the caller must treat that as "unreadable", never compare it, since two
# unreadable reads are equal to each other without the file being unchanged.
_opt_builder_fingerprint() { # <path>
    if [ ! -e "$1" ]; then
        echo "absent"
        return
    fi
    local out
    out=$(stat -c '%i %Y %s %a %u %g' "$1" 2>/dev/null) || true
    case "$out" in
        ''|*[!0-9\ ]*) ;;
        *) echo "$out"; return ;;
    esac
    out=$(stat -f '%i %m %z %p %u %g' "$1" 2>/dev/null) || true
    case "$out" in
        ''|*[!0-9\ ]*) ;;
        *) echo "$out" ;;
    esac
}

echo "== refuses without root =="
# The self-hosted CI runner shares the production machine, which can
# legitimately have this helper installed already — "installed nothing"
# has to hold on a machine that starts with the file present just as much as
# on one that starts without it, so this records a fingerprint before the
# run and asserts it is UNCHANGED after, rather than asserting absence.
_target=/opt/builder/libexec/model-provider
_before=$(_opt_builder_fingerprint "$_target")
out=$(sh "$INSTALLER" 2>&1)
rc=$?
assert_rc 2 "$rc" "install-model-provider.sh must refuse when not running as root"
assert_contains "$out" "must run as root" "and says so"
_after=$(_opt_builder_fingerprint "$_target")
if [ -z "$_before" ] || [ -z "$_after" ]; then
    _FAIL=$((_FAIL + 1))
    echo "  FAIL: must not have installed anything"
    echo "        could not read a stat fingerprint for $_target — it exists but" \
         "neither stat form could be read, so before/after cannot be compared"
else
    assert_eq "$_before" "$_after" "must not have installed anything"
fi

finish
