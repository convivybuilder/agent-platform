#!/bin/bash
# ci/macos-vm's plists (the macOS-CI-in-a-VM runbook in the knowledge base,
# step 4 (the job loop)): the two per-slot job-loop LaunchDaemons, which
# must lint, carry no UserName (so each runs as root), and name the
# installed job-loop script path; and the two per-slot boot-agent
# LaunchAgents, which must lint, run only in mac-ci's Aqua session, and
# name the installed boot-agent script path. None of the four is installed
# by this repo; this reads the checked-in files directly.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

DIR="$REPO_ROOT/ci/macos-vm"
SCRIPT_PATH="/usr/local/libexec/convivy-ci/convivy-ci-job-loop"
BOOT_AGENT_SCRIPT_PATH="/usr/local/libexec/convivy-ci/convivy-ci-boot-agent"

check_plist() { # <plist file> <expected label> <expected slot arg>
    local plist="$1" label="$2" slot="$3" out

    out=$(plutil -lint "$plist" 2>&1)
    assert_contains "$out" "OK" "$plist lints clean"

    plutil -extract UserName raw "$plist" >/dev/null 2>&1
    assert_rc 1 "$?" "$plist carries no UserName key"

    out=$(plutil -extract Label raw -o - "$plist" 2>/dev/null)
    assert_eq "$label" "$out" "$plist's Label is $label"

    out=$(plutil -extract KeepAlive raw -o - "$plist" 2>/dev/null)
    assert_eq "true" "$out" "$plist sets KeepAlive true"

    out=$(plutil -extract RunAtLoad raw -o - "$plist" 2>/dev/null)
    assert_eq "true" "$out" "$plist sets RunAtLoad true"

    out=$(plutil -extract ProgramArguments.0 raw -o - "$plist" 2>/dev/null)
    assert_eq "/bin/bash" "$out" "$plist runs the script under /bin/bash"

    out=$(plutil -extract ProgramArguments.1 raw -o - "$plist" 2>/dev/null)
    assert_eq "$SCRIPT_PATH" "$out" "$plist names the installed script path"

    out=$(plutil -extract ProgramArguments.2 raw -o - "$plist" 2>/dev/null)
    assert_eq "$slot" "$out" "$plist passes its own slot number as the one argument"

    out=$(plutil -extract StandardOutPath raw -o - "$plist" 2>/dev/null)
    assert_contains "$out" "/var/log/convivy-ci/" "$plist's StandardOutPath is under /var/log/convivy-ci/"

    out=$(plutil -extract StandardErrorPath raw -o - "$plist" 2>/dev/null)
    assert_contains "$out" "/var/log/convivy-ci/" "$plist's StandardErrorPath is under /var/log/convivy-ci/"
}

check_plist "$DIR/com.convivy.mac-ci-slot1.plist" "com.convivy.mac-ci-slot1" "1"
check_plist "$DIR/com.convivy.mac-ci-slot2.plist" "com.convivy.mac-ci-slot2" "2"

check_boot_agent_plist() { # <plist file> <expected label> <expected slot arg>
    local plist="$1" label="$2" slot="$3" out

    out=$(plutil -lint "$plist" 2>&1)
    assert_contains "$out" "OK" "$plist lints clean"

    plutil -extract UserName raw "$plist" >/dev/null 2>&1
    assert_rc 1 "$?" "$plist carries no UserName key"

    out=$(plutil -extract Label raw -o - "$plist" 2>/dev/null)
    assert_eq "$label" "$out" "$plist's Label is $label"

    out=$(plutil -extract LimitLoadToSessionType raw -o - "$plist" 2>/dev/null)
    assert_eq "Aqua" "$out" "$plist loads only in the Aqua (GUI) session"

    out=$(plutil -extract KeepAlive raw -o - "$plist" 2>/dev/null)
    assert_eq "true" "$out" "$plist sets KeepAlive true"

    out=$(plutil -extract RunAtLoad raw -o - "$plist" 2>/dev/null)
    assert_eq "true" "$out" "$plist sets RunAtLoad true"

    out=$(plutil -extract ProgramArguments.0 raw -o - "$plist" 2>/dev/null)
    assert_eq "/bin/bash" "$out" "$plist runs the script under /bin/bash"

    out=$(plutil -extract ProgramArguments.1 raw -o - "$plist" 2>/dev/null)
    assert_eq "$BOOT_AGENT_SCRIPT_PATH" "$out" "$plist names the installed boot-agent script path"

    out=$(plutil -extract ProgramArguments.2 raw -o - "$plist" 2>/dev/null)
    assert_eq "$slot" "$out" "$plist passes its own slot number as the one argument"

    out=$(plutil -extract StandardOutPath raw -o - "$plist" 2>/dev/null)
    assert_eq "/Library/Logs/convivy-ci/boot-agent-slot$slot.out.log" "$out" \
        "$plist's StandardOutPath is under /Library/Logs/convivy-ci/, not a macOS home directory path"

    out=$(plutil -extract StandardErrorPath raw -o - "$plist" 2>/dev/null)
    assert_eq "/Library/Logs/convivy-ci/boot-agent-slot$slot.err.log" "$out" \
        "$plist's StandardErrorPath is under /Library/Logs/convivy-ci/, not a macOS home directory path"
}

check_boot_agent_plist "$DIR/com.convivy.mac-ci-boot-agent-slot1.plist" "com.convivy.mac-ci-boot-agent-slot1" "1"
check_boot_agent_plist "$DIR/com.convivy.mac-ci-boot-agent-slot2.plist" "com.convivy.mac-ci-boot-agent-slot2" "2"

finish
