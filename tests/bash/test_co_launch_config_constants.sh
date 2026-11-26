#!/bin/bash
# Pins the REAL bin/co's two launch-config constants (the security review,
# round 2): _co_launch_config_path must stay exactly
# /usr/local/etc/convivy/co-launch.env, and _co_launch_config_trusted_uid must
# stay exactly 0. Neither is overridable from the environment or the command
# line — the only way a test moves them is sed-rewriting a COPY of this file
# (tests/bash/lib.sh's co_launch_config_copy, used by every other test that
# exercises CO_PERMISSION_MODE/CO_REMOTE_CONTROL). This file is what keeps a
# test copy from drifting into the shipped values: if a future edit changed
# the real constant instead of a copy's, this is the test that would catch it.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

CO="$REPO_ROOT/bin/co"

actual_path=$(grep -E '^_co_launch_config_path=' "$CO" | head -1 | cut -d= -f2-)
actual_uid=$(grep -E '^_co_launch_config_trusted_uid=' "$CO" | head -1 | cut -d= -f2-)

assert_eq "/usr/local/etc/convivy/co-launch.env" "$actual_path" \
    "bin/co's _co_launch_config_path is the shipped path"
assert_eq "0" "$actual_uid" \
    "bin/co's _co_launch_config_trusted_uid is the shipped trusted uid"

finish
