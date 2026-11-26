#!/bin/bash
# Behavioral tests for ci/macos-vm/convivy-ci-boot-agent — the per-slot boot
# agent for the CI host's macOS CI VMs (the macOS-CI-in-a-VM runbook in the
# knowledge base, step 4 (the job loop)). The script is NOT installed
# anywhere by this repo; these tests exercise it exactly where it lives, by
# sourcing it for its functions (the BASH_SOURCE guard at its bottom returns
# before running main — the same idiom convivy-ci-job-loop's own tests use)
# and then overriding ID_BIN and TART_PATH before calling `main` or a
# function directly.
#
# No test runs a real tart, launchctl or a real /var/run path: ID_BIN is a
# stub that prints a configurable username, and TART_PATH is pointed at a
# scratch bin directory holding a stub `tart` that logs its own argv.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

AGENT="$REPO_ROOT/ci/macos-vm/convivy-ci-boot-agent"
# shellcheck source=/dev/null
. "$AGENT"

SCRATCH=$(mktemp -d)
STUBBIN="$SCRATCH/bin"
mkdir -p "$STUBBIN"

# id stub: `id -un` prints $STUB_ID_USER (default mac-ci).
cat > "$STUBBIN/id" <<'EOF'
#!/bin/bash
if [ "$1" = "-un" ]; then
    printf '%s\n' "${STUB_ID_USER:-mac-ci}"
    exit 0
fi
exit 1
EOF
chmod +x "$STUBBIN/id"
ID_BIN="$STUBBIN/id"
STUB_ID_USER=mac-ci
export STUB_ID_USER

# tart stub: logs its own argv to TART_LOG and exits 0.
cat > "$STUBBIN/tart" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "${TART_LOG:-/dev/null}"
exit 0
EOF
chmod +x "$STUBBIN/tart"
TART_PATH="$STUBBIN:/usr/bin:/bin:/usr/sbin:/sbin"

# TART_LOG is read by the tart stub above as an EXTERNAL PROCESS, not by code
# running in this shell, so it must be exported — an ordinary variable is
# invisible to it.
export TART_LOG

# === main refuses a slot other than 1 or 2 =================================
echo "== main refuses a slot other than 1 or 2 =="
out=$(main 3 2>&1); rc=$?
assert_rc 2 "$rc" "slot 3 is refused with exit 2"
assert_contains "$out" "refused: slot must be 1 or 2" "the refusal names the reason"

out=$(main "" 2>&1); rc=$?
assert_rc 2 "$rc" "an empty slot argument is refused with exit 2"

out=$(main "bogus" 2>&1); rc=$?
assert_rc 2 "$rc" "a non-numeric slot argument is refused with exit 2"

# === main refuses to run as anyone but mac-ci ===============================
echo "== main refuses to run as anyone but mac-ci =="
STUB_ID_USER=someone-else
out=$(main 1 2>&1); rc=$?
assert_rc 2 "$rc" "running as someone-else is refused with exit 2"
assert_contains "$out" "refused: must run as mac-ci" "the refusal names the reason"
assert_contains "$out" "someone-else" "the refusal names the user it actually ran as"
STUB_ID_USER=mac-ci

# === _handle_one_boot_request rejects a line that is not ci-<slot>-<digits> =
echo "== _handle_one_boot_request rejects a line that does not match ci-<slot>-<digits> =="

# assert_not_contains isn't in lib.sh; a local helper mirroring the one the
# job-loop suite defines for the same leakage-style check.
assert_not_contains_fn() { # <haystack> <needle> <msg>
    case "$1" in
        *"$2"*)
            _FAIL=$((_FAIL + 1))
            echo "  FAIL: $3"
            echo "        found: [$2]"
            echo "        in:    [$1]"
            ;;
        *)
            _PASS=$((_PASS + 1))
            ;;
    esac
}

reject_case() { # <slot> <line> <msg>
    local slot=$1 line=$2 msg=$3 fifo="" out=""
    fifo="$SCRATCH/fifo-reject-$RANDOM"
    mkfifo "$fifo"
    TART_LOG="$SCRATCH/tart-reject.log"
    : > "$TART_LOG"
    ( printf '%s\n' "$line" > "$fifo" ) &
    out=$(_handle_one_boot_request "$slot" "$fifo" 2>&1)
    wait
    assert_eq "" "$(cat "$TART_LOG")" "$msg: tart is never run"
    assert_contains "$out" "refused: line did not match" "$msg: the refusal is logged"
    if [ -n "$line" ]; then
        assert_not_contains_fn "$out" "$line" "$msg: the rejected line is never echoed back"
    fi
    rm -f "$fifo"
}

reject_case 1 "ci-2-123" "another slot's prefix"
reject_case 1 "ci-1-123 extra" "extra tokens after the name"
reject_case 1 "/etc/passwd" "a path"
reject_case 1 "" "an empty line"

# === _handle_one_boot_request runs the stubbed tart for a valid name ========
echo "== _handle_one_boot_request runs the stubbed tart with exactly the fixed flags =="
FIFO_OK="$SCRATCH/fifo-ok"
mkfifo "$FIFO_OK"
TART_LOG="$SCRATCH/tart-ok.log"
: > "$TART_LOG"

( printf '%s\n' "ci-1-1700000000" > "$FIFO_OK" ) &
out=$(_handle_one_boot_request 1 "$FIFO_OK" 2>&1)
wait

tart_log=$(cat "$TART_LOG")
assert_eq "run ci-1-1700000000 --no-graphics --net-softnet-block=@host,224.0.0.0/4" "$tart_log" \
    "tart runs with exactly the fixed flags, on the handed-over clone name"
assert_contains "$out" "received clone ci-1-1700000000" "the received clone name is logged"
assert_contains "$out" "tart exited 0" "the tart exit code is logged"

# === _handle_one_boot_request sleeps rather than spins when it cannot open
# the handover fifo ==========================================================
# Regression test for the live incident: this host had no group named
# mac-ci, so the fifo's group stayed wheel, mac-ci's own open of it failed
# with "Permission denied", and the old code's `read ... || return 0` went
# straight back to the top of main's loop with no pause at all — spinning
# and writing about 800MB of log in ten minutes. A fifo with mode 000
# stands in for that failure here: this test runs as a non-root developer,
# so the open is refused the same way.
echo "== _handle_one_boot_request sleeps rather than spins when it cannot open the fifo =="
cat > "$STUBBIN/sleep" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "${SLEEP_LOG:-/dev/null}"
exit 0
EOF
chmod +x "$STUBBIN/sleep"
SLEEP_BIN="$STUBBIN/sleep"
SLEEP_LOG="$SCRATCH/sleep.log"
export SLEEP_LOG
: > "$SLEEP_LOG"

UNREADABLE_FIFO="$SCRATCH/fifo-unreadable"
mkfifo -m 000 "$UNREADABLE_FIFO"
TART_LOG="$SCRATCH/tart-unreadable.log"
: > "$TART_LOG"

out=$(_handle_one_boot_request 1 "$UNREADABLE_FIFO" 2>/dev/null)
rc=$?
assert_rc 0 "$rc" "a fifo it cannot open still returns 0, so main's loop keeps running"
assert_eq "" "$(cat "$TART_LOG")" "tart is never run when the fifo cannot be opened"
assert_contains "$out" "failed: could not open or read the handover fifo" \
    "the failure is logged, naming what happened, without echoing any data"
assert_eq "1" "$(grep -c -- '^5$' "$SLEEP_LOG")" \
    "the agent sleeps 5 seconds before returning, rather than spinning straight back around"

rm -f "$UNREADABLE_FIFO"

rm -rf "$SCRATCH"
finish
