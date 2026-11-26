#!/bin/bash
# sbin/model-provider — CQ·667 slice 1 of E34. Nothing here enforces anything
# yet (no caller reads this record); this pins the tool itself: the root +
# SUDO_USER gates, the known-provider refusal before any write, the record
# format (provider, operator, UTC time), that enabling an already-present
# provider keeps its original line, that several names in one call cause
# exactly one gateway restart, `disable` removing a line again, and the
# gateway-restart domain selection: system domain first, then the operator's
# own gui domain, then — on neither — leaving the record written with no
# restart attempted; and the Linux path (systemctl try-restart on the system
# unit, no --user).
#
# RECORD has no environment override (lib/agent-platform/model_providers.py's
# own contract), so the only way a test moves it is a COPY of the script with
# RECORD= sed-rewritten — the same idiom tests/bash/lib.sh's
# co_launch_config_copy uses for bin/co's launch-config path.
#
# `sudo` is stubbed to exec its argv directly (never elevating anything for
# real) behind a fake `id` that answers `id -u` (bare) as 0 — so the script's
# own root check passes with no real privilege change — and `id -u <name>`
# for the one synthetic operator name below, so restart_gateway's
# `gui/$(id -u "$SUDO_USER")/...` resolves without touching a real account
# (the same idiom tests/bash/test_install_individuator.sh uses).
#
# `launchctl` is THIS FILE's OWN stub (written into $sudo_dir, ahead of
# tests/bash/lib.sh's global one on PATH), because the global stub's `print`
# always fails and so can never stand in for either install shape. It logs
# every call to $LAUNCHCTL_STUB_LOG and answers `print system/<label>` or
# `print gui/<uid>/<label>` as loaded only when MP_TEST_LAUNCHCTL_MODE names
# that domain ("system" or "gui"; default "gui", preserving this file's
# original LaunchAgent-install assumption for the tests that don't care which
# domain); any other value (e.g. "none") answers neither domain as loaded,
# for the "job is loaded nowhere" case. `kickstart` always succeeds.
#
# `uname`/`systemctl` are faked only for the Linux-path tests, by
# make_linux_stub, independent of the launchctl stub above.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

TOOL="$REPO_ROOT/sbin/model-provider"
OPERATOR_UID=9001
OPERATOR_NAME=probe-operator

# model_provider_copy <dest-dir> <record-path> -> prints the path of a
# sbin/model-provider copy with RECORD= rewritten to <record-path>, the one
# way a test moves it (no environment override, by design).
model_provider_copy() { # <dest-dir> <record-path>
    local dest=$1 record_path=$2 copy
    mkdir -p "$dest"
    copy="$dest/model-provider"
    cp "$TOOL" "$copy"
    sed -i.bak "s#^RECORD=.*#RECORD=$record_path#" "$copy"
    rm -f "$copy.bak"
    chmod +x "$copy"
    printf '%s\n' "$copy"
}

# make_sudo_stub -> echoes a dir to prepend to PATH. See tests/bash/
# test_install_individuator.sh's make_sudo_stub for the full rationale; this
# is the same idiom, narrowed to the one synthetic operator this file uses.
make_sudo_stub() {
    local sudo_dir id_dir
    sudo_dir=$(mktemp -d)
    id_dir=$(mktemp -d)
    cat > "$id_dir/id" <<EOF
#!/bin/bash
if [ "\$1" = "-u" ] && [ "\$#" -eq 1 ]; then
    echo 0
elif [ "\$1" = "-u" ]; then
    case "\$2" in
        $OPERATOR_NAME) echo $OPERATOR_UID ;;
        *) exit 1 ;;
    esac
else
    exec /usr/bin/id "\$@"
fi
EOF
    chmod +x "$id_dir/id"
    cat > "$sudo_dir/sudo" <<EOF
#!/bin/bash
PATH="$id_dir:\$PATH" exec "\$@"
EOF
    chmod +x "$sudo_dir/sudo"

    cat > "$sudo_dir/launchctl" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "${LAUNCHCTL_STUB_LOG:-/dev/null}"
mode="${MP_TEST_LAUNCHCTL_MODE:-gui}"
case "$1" in
    print)
        case "$2" in
            system/*)
                if [ "$mode" = "system" ]; then
                    echo "state = running"
                    exit 0
                fi
                echo "Bad request" >&2
                exit 1
                ;;
            gui/*)
                if [ "$mode" = "gui" ]; then
                    echo "state = running"
                    exit 0
                fi
                exit 1
                ;;
            *)
                exit 1
                ;;
        esac
        ;;
    kickstart)
        [ "${MP_TEST_KICKSTART_FAIL:-0}" = "1" ] && exit 1
        exit 0
        ;;
    *)
        exit 0
        ;;
esac
EOF
    chmod +x "$sudo_dir/launchctl"

    echo "$sudo_dir"
}

# make_linux_stub -> echoes a dir to prepend to PATH ahead of $sudo_dir, for
# the Linux-path tests only. Fakes `uname -s` as "Linux" (model-provider's
# own `case "$(uname -s)"` is the only thing read) and `systemctl`, which
# logs every call to $SYSTEMCTL_STUB_LOG and makes `try-restart` fail when
# MP_TEST_SYSTEMCTL_MODE=fail (standing in for a stopped/not-loaded unit;
# default "ok" succeeds).
make_linux_stub() {
    local dir
    dir=$(mktemp -d)
    cat > "$dir/uname" <<'EOF'
#!/bin/bash
[ "$1" = "-s" ] && { echo "Linux"; exit 0; }
exec /usr/bin/uname "$@"
EOF
    chmod +x "$dir/uname"
    cat > "$dir/systemctl" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "${SYSTEMCTL_STUB_LOG:-/dev/null}"
case "$1" in
    try-restart)
        [ "${MP_TEST_SYSTEMCTL_MODE:-ok}" = "fail" ] && exit 5
        exit 0
        ;;
    *)
        exit 0
        ;;
esac
EOF
    chmod +x "$dir/systemctl"
    echo "$dir"
}

sudo_dir=$(make_sudo_stub)

echo "== refuses without root =="
record=$(mktemp -d)/model-providers
copy=$(model_provider_copy "$(mktemp -d)" "$record")
out=$(SUDO_USER="$OPERATOR_NAME" "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 2 "$rc" "refuses when not running as root"
assert_contains "$out" "must run as root" "and says so"
[ -f "$record" ] && { _FAIL=$((_FAIL + 1)); echo "  FAIL: no record should have been written"; }

echo "== refuses with no SUDO_USER, even once root is satisfied =="
record=$(mktemp -d)/model-providers
copy=$(model_provider_copy "$(mktemp -d)" "$record")
out=$(PATH="$sudo_dir:$PATH" env -u SUDO_USER sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 2 "$rc" "refuses with no SUDO_USER"
assert_contains "$out" "no SUDO_USER" "and names what was missing"
[ -f "$record" ] && { _FAIL=$((_FAIL + 1)); echo "  FAIL: no record should have been written"; }

echo "== refuses with SUDO_USER=root =="
record=$(mktemp -d)/model-providers
copy=$(model_provider_copy "$(mktemp -d)" "$record")
out=$(SUDO_USER=root PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 2 "$rc" "refuses with SUDO_USER=root"
assert_contains "$out" "SUDO_USER=root" "and names what was refused"
[ -f "$record" ] && { _FAIL=$((_FAIL + 1)); echo "  FAIL: no record should have been written"; }

echo "== an unknown provider name is refused before anything is written =="
record=$(mktemp -d)/model-providers
copy=$(model_provider_copy "$(mktemp -d)" "$record")
out=$(SUDO_USER="$OPERATOR_NAME" PATH="$sudo_dir:$PATH" sudo "$copy" enable bogus 2>&1)
rc=$?
assert_rc 2 "$rc" "refuses an unknown provider name"
assert_contains "$out" "unknown provider 'bogus'" "and names it"
[ -f "$record" ] && { _FAIL=$((_FAIL + 1)); echo "  FAIL: no record should have been written for an unknown name"; }

echo "== a known-plus-unknown call refuses before writing the known one either =="
record=$(mktemp -d)/model-providers
copy=$(model_provider_copy "$(mktemp -d)" "$record")
SUDO_USER="$OPERATOR_NAME" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek bogus >/dev/null 2>&1
[ -f "$record" ] && { _FAIL=$((_FAIL + 1)); echo "  FAIL: deepseek must not have been written when bogus was rejected"; } || { _PASS=$((_PASS + 1)); }

echo "== enable writes one tab-separated provider/operator/time line (DoD line 5) =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
out=$(SUDO_USER="$OPERATOR_NAME" LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 0 "$rc" "enable deepseek succeeds"
line=$(cat "$record")
assert_eq "3" "$(printf '%s' "$line" | awk -F'\t' '{print NF}')" "the record line has exactly three tab-separated fields"
assert_eq "deepseek" "$(printf '%s' "$line" | cut -f1)" "field 1 is the provider"
assert_eq "$OPERATOR_NAME" "$(printf '%s' "$line" | cut -f2)" "field 2 is the operator (SUDO_USER)"
case "$(printf '%s' "$line" | cut -f3)" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z) _PASS=$((_PASS + 1)) ;;
    *) _FAIL=$((_FAIL + 1)); echo "  FAIL: field 3 is not a UTC ISO-8601 time: $(printf '%s' "$line" | cut -f3)" ;;
esac
mode=$(stat -f '%Lp' "$record" 2>/dev/null || stat -c '%a' "$record" 2>/dev/null)
assert_eq "644" "$mode" "the record is written mode 0644"

echo "== enabling several names in one call causes exactly one gateway restart =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
SUDO_USER="$OPERATOR_NAME" LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek moonshot xiaomi >/dev/null 2>&1
assert_eq "3" "$(wc -l < "$record" | tr -d ' ')" "all three enabled providers got a line"
kickstarts=$(grep -c '^kickstart' "$LAUNCHCTL_STUB_LOG")
assert_eq "1" "$kickstarts" "exactly one launchctl kickstart for three provider names in one call"
assert_contains "$(cat "$LAUNCHCTL_STUB_LOG")" "gui/$OPERATOR_UID/com.convivy.llm-gateway" \
    "the restart targets the operator's own GUI domain (uid derived from SUDO_USER)"

echo "== enabling a name already present keeps its original line =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
SUDO_USER="$OPERATOR_NAME" LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek >/dev/null 2>&1
first_line=$(cat "$record")
sleep 1
SUDO_USER="$OPERATOR_NAME" LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek >/dev/null 2>&1
assert_eq "$first_line" "$(cat "$record")" "re-enabling deepseek did not rewrite its line"
assert_eq "1" "$(wc -l < "$record" | tr -d ' ')" "still exactly one line, not a duplicate"

echo "== disable removes the line and restarts once =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
SUDO_USER="$OPERATOR_NAME" LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek moonshot >/dev/null 2>&1
: > "$LAUNCHCTL_STUB_LOG"
out=$(SUDO_USER="$OPERATOR_NAME" LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" disable moonshot 2>&1)
rc=$?
assert_rc 0 "$rc" "disable moonshot succeeds"
assert_eq "1" "$(wc -l < "$record" | tr -d ' ')" "one line remains"
assert_eq "deepseek" "$(cut -f1 "$record")" "the remaining line is deepseek, not moonshot"
assert_eq "1" "$(grep -c '^kickstart' "$LAUNCHCTL_STUB_LOG")" "disable also restarts exactly once"

echo "== list prints the record, or says none when absent =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
out=$(SUDO_USER="$OPERATOR_NAME" PATH="$sudo_dir:$PATH" sudo "$copy" list 2>&1)
assert_contains "$out" "no provider enabled" "list with no record says so"
SUDO_USER="$OPERATOR_NAME" PATH="$sudo_dir:$PATH" sudo "$copy" enable zai >/dev/null 2>&1
out=$(SUDO_USER="$OPERATOR_NAME" PATH="$sudo_dir:$PATH" sudo "$copy" list 2>&1)
assert_contains "$out" "zai	$OPERATOR_NAME	" "list prints the enabled provider's line"

echo "== macOS: restart targets the system domain when the job is loaded there =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
out=$(SUDO_USER="$OPERATOR_NAME" MP_TEST_LAUNCHCTL_MODE=system LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 0 "$rc" "enable succeeds when the job is loaded in the system domain"
assert_eq "1" "$(grep -c '^kickstart' "$LAUNCHCTL_STUB_LOG")" "exactly one restart"
assert_contains "$(cat "$LAUNCHCTL_STUB_LOG")" "kickstart -k system/com.convivy.llm-gateway" \
    "the restart targets the system domain"
case "$(cat "$LAUNCHCTL_STUB_LOG")" in
    *gui/*) _FAIL=$((_FAIL + 1)); echo "  FAIL: must not probe or target the gui domain once the system domain holds the job" ;;
    *) _PASS=$((_PASS + 1)) ;;
esac

echo "== macOS: a found domain whose kickstart itself fails still does not fail the enable =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
out=$(SUDO_USER="$OPERATOR_NAME" MP_TEST_LAUNCHCTL_MODE=system MP_TEST_KICKSTART_FAIL=1 LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 0 "$rc" "enable still succeeds when launchctl kickstart itself fails"
assert_eq "deepseek" "$(cut -f1 "$record")" "the record is still written"
assert_contains "$out" "could not restart" "and warns that the restart itself failed"

echo "== macOS: restart falls back to the operator's gui domain when the system domain has no job =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
out=$(SUDO_USER="$OPERATOR_NAME" MP_TEST_LAUNCHCTL_MODE=gui LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 0 "$rc" "enable succeeds when the job is loaded in the gui domain"
assert_contains "$(cat "$LAUNCHCTL_STUB_LOG")" "print system/com.convivy.llm-gateway" \
    "the system domain is probed first"
assert_contains "$(cat "$LAUNCHCTL_STUB_LOG")" "kickstart -k gui/$OPERATOR_UID/com.convivy.llm-gateway" \
    "and the restart falls back to the operator's own gui domain"

echo "== macOS: a gateway job loaded in neither domain keeps the record and needs no restart =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
LAUNCHCTL_STUB_LOG=$(mktemp)
out=$(SUDO_USER="$OPERATOR_NAME" MP_TEST_LAUNCHCTL_MODE=none LAUNCHCTL_STUB_LOG="$LAUNCHCTL_STUB_LOG" PATH="$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 0 "$rc" "enable still succeeds when the gateway job is not loaded in either domain"
assert_eq "deepseek" "$(cut -f1 "$record")" "the record is still written"
assert_contains "$out" "no restart needed" "and says no restart was needed"
assert_eq "0" "$(grep -c '^kickstart' "$LAUNCHCTL_STUB_LOG")" "kickstart is never attempted when neither domain holds the job"

echo "== Linux: restart uses systemctl try-restart on the system unit, no --user =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
linux_dir=$(make_linux_stub)
SYSTEMCTL_STUB_LOG=$(mktemp)
out=$(SUDO_USER="$OPERATOR_NAME" SYSTEMCTL_STUB_LOG="$SYSTEMCTL_STUB_LOG" PATH="$linux_dir:$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 0 "$rc" "enable succeeds on Linux"
assert_contains "$(cat "$SYSTEMCTL_STUB_LOG")" "try-restart com.convivy.llm-gateway.service" \
    "systemctl try-restart targets the system unit by name"
case "$(cat "$SYSTEMCTL_STUB_LOG")" in
    *--user*) _FAIL=$((_FAIL + 1)); echo "  FAIL: must not pass --user — this is a system unit" ;;
    *) _PASS=$((_PASS + 1)) ;;
esac

echo "== Linux: a stopped/not-loaded unit still succeeds and needs no restart =="
record_dir=$(mktemp -d)
record="$record_dir/model-providers"
copy=$(model_provider_copy "$(mktemp -d)" "$record")
linux_dir=$(make_linux_stub)
SYSTEMCTL_STUB_LOG=$(mktemp)
out=$(SUDO_USER="$OPERATOR_NAME" MP_TEST_SYSTEMCTL_MODE=fail SYSTEMCTL_STUB_LOG="$SYSTEMCTL_STUB_LOG" PATH="$linux_dir:$sudo_dir:$PATH" sudo "$copy" enable deepseek 2>&1)
rc=$?
assert_rc 0 "$rc" "enable still succeeds when try-restart reports the unit is not running"
assert_eq "deepseek" "$(cut -f1 "$record")" "the record is still written"
assert_contains "$out" "no restart needed" "and says no restart was needed"

finish
