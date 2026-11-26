#!/bin/bash
# Behavioral tests for ci/macos-vm/convivy-ci-job-loop — the per-slot job loop
# for the CI host's macOS CI VMs (the macOS-CI-in-a-VM runbook in the
# knowledge base, step 4 (the job loop)). The script is NOT installed
# anywhere by this repo; these
# tests exercise it exactly where it lives, by sourcing it for its functions
# (the BASH_SOURCE guard at its bottom returns before running main — the same
# idiom gateway/llm-gateway-run.sh uses) and then overriding `t`, CURL_BIN,
# DATE_BIN and SLEEP_BIN before calling `main` or a function directly.
#
# No test runs tart, softnet, launchctl or sudo, and none reads a real
# /var/root path or a real credential: GITHUB_APP_KEY is pointed at a
# throwaway key generated in a scratch dir, and every GitHub response is a
# canned, clearly-fake string (fake-token-AAAA, fake-jit-config-AAAA) from a
# curl stub keyed off which endpoint appears in its own argv.
#
# DATE_BIN is stubbed to always print a fixed value, so every job's clone
# name is deterministic: slot 1 is always ci-1-1700000000.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

LOOP="$REPO_ROOT/ci/macos-vm/convivy-ci-job-loop"
# shellcheck source=/dev/null
. "$LOOP"

CLONE1="ci-1-1700000000"

assert_not_contains() { # <haystack> <needle> <msg>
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

SCRATCH=$(mktemp -d)
STUBBIN="$SCRATCH/bin"
mkdir -p "$STUBBIN"

# A throwaway RSA key, never a real App credential, so _jwt has something to
# sign with.
openssl genrsa -out "$SCRATCH/key.pem" 2048 >/dev/null 2>&1
GITHUB_APP_KEY="$SCRATCH/key.pem"

# date stub: +%s always 1700000000; -u +FORMAT (log()'s call shape) a fixed
# ISO stamp. Keeps every clone name and log timestamp deterministic.
cat > "$STUBBIN/date" <<'EOF'
#!/bin/bash
if [ "$1" = "-u" ]; then
    echo "2026-01-01T00:00:00Z"
else
    echo 1700000000
fi
EOF
chmod +x "$STUBBIN/date"
DATE_BIN="$STUBBIN/date"

# sleep stub: a no-op, so the five-minute wait loop in _clone_and_boot runs
# at test speed instead of up to 300 real seconds. Logs its own argv to
# SLEEP_LOG (when set) so a scenario that refuses to run at all can prove
# it paused — with this value — rather than spinning straight back around.
cat > "$STUBBIN/sleep" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "${SLEEP_LOG:-/dev/null}"
exit 0
EOF
chmod +x "$STUBBIN/sleep"
SLEEP_BIN="$STUBBIN/sleep"

# sleep-real-short: a real, brief sleep (never the no-op stub above) for
# _clone_and_boot's handover-fifo wait loop in scenarios where
# start_boot_reader (below) must actually win its race with that loop: the
# no-op stub returns in well under a millisecond, which is not reliably
# enough real wall-clock time for a freshly forked reader process to poll
# for the fifo and open it. Scenarios that need the handover to fail
# instead (nobody ever reads) keep the no-op stub, since a faster bound
# there only makes that assertion faster, not wrong.
cat > "$STUBBIN/sleep-real-short" <<'EOF'
#!/bin/bash
exec /bin/sleep 0.02
EOF
chmod +x "$STUBBIN/sleep-real-short"

# dscl stub: reports the boot handover group exists, by default — every
# scenario below runs as a non-root developer with no real convivy-ci
# group on this machine, so this stands in for it; only the group-missing
# scenario overrides DSCL_BIN to fail closed.
cat > "$STUBBIN/dscl" <<'EOF'
#!/bin/bash
exit 0
EOF
chmod +x "$STUBBIN/dscl"
DSCL_BIN="$STUBBIN/dscl"

# chgrp stub: a no-op success. These tests run as a non-root developer, so
# a real chgrp to $BOOT_GROUP (or the handover directory's own chgrp) would
# fail with "illegal group name" — only the chgrp-failure scenario and the
# fifo-permission block below override this to something else.
cat > "$STUBBIN/chgrp" <<'EOF'
#!/bin/bash
exit 0
EOF
chmod +x "$STUBBIN/chgrp"
CHGRP_BIN="$STUBBIN/chgrp"

# stat stub: reports root ownership and mode 600 for any path, regardless —
# these tests run as a non-root developer, so a real file they create is
# never really root-owned, and _load_host_isolation_config (CQ-729) refuses
# a config file that is not. Only the dedicated host-isolation-config
# scenarios below override STAT_BIN to drive its owner/mode refusal paths
# directly, the same way the existing fifo-permission block overrides it
# for _ensure_boot_fifo's own checks.
cat > "$STUBBIN/stat-default" <<'EOF'
#!/bin/bash
case "$2" in
    %Su) printf 'root\n' ;;
    %Sg) printf 'wheel\n' ;;
    %Lp) printf '600\n' ;;
esac
EOF
chmod +x "$STUBBIN/stat-default"
STAT_BIN="$STUBBIN/stat-default"

# Default host-isolation config (CQ-729): documentation-range addresses
# (RFC 5737 TEST-NET-1, RFC 3849), never a real host's. _load_host_isolation_config
# reads this on every call to main() below that does not override
# HOST_ISOLATION_CONF itself, so every scenario that does not test the
# config load directly still has real values to send to the guest probe.
HOST_ISOLATION_CONF="$SCRATCH/host-isolation.conf"
cat > "$HOST_ISOLATION_CONF" <<'EOF'
HOST_LAN_ADDR=192.0.2.1
HOST_ROUTER_ADDR=192.0.2.254
HOST_TAILNET_ADDR_V4=192.0.2.2
HOST_TAILNET_ADDR_V6=2001:db8::2
EOF

# lsof stub: a default, non-empty host port list (CQ-729's
# _check_host_isolation refuses outright on an empty one), so every scenario
# that does not test the isolation check itself still reaches its own
# mint/boot-failure/signal behaviour instead of refusing here first. The
# dedicated isolation-check scenarios near the end of this file override
# LSOF_BIN with their own stub.
cat > "$STUBBIN/lsof-default" <<'EOF'
#!/bin/bash
cat <<'LSOF'
COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME
proc 1 root 3u IPv4 0x1 0t0 TCP *:4321 (LISTEN)
LSOF
EOF
chmod +x "$STUBBIN/lsof-default"
LSOF_BIN="$STUBBIN/lsof-default"

# start_boot_reader <fifo> <log> -> prints the reader's pid. Stands in for
# convivy-ci-boot-agent: polls for the fifo to exist (main's own
# _ensure_boot_fifo creates it fresh, inside the same main() call this
# reader's writer counterpart — _clone_and_boot — runs from, so the fifo
# may not exist yet when this is started) and then reads exactly one line,
# appending it to <log>. The poll uses a real, short sleep, since this runs
# as its own process, outside the script under test, and must notice the
# fifo's creation at real speed regardless of what SLEEP_BIN is set to for
# the scenario. Its own stdout/stderr are redirected away from whatever
# this test file's own are connected to (never inherited) — a reader that
# loses its race with _clone_and_boot's bound (if the caller forgot to
# arrange real time for it, say) blocks forever in that case, and an
# inherited pipe would then never see EOF; a leaked process logging nothing
# anywhere does not hang a `| tail` on the caller's own output.
start_boot_reader() { # <fifo> <log>
    (
        tries=0
        while [ ! -p "$1" ]; do
            tries=$((tries + 1))
            if [ "$tries" -gt 500 ]; then
                echo "start_boot_reader: the fifo never appeared: $1" >&2
                exit 1
            fi
            /bin/sleep 0.01
        done
        IFS= read -r line < "$1" && printf '%s\n' "$line" >> "$2"
    ) >/dev/null 2>&1 &
    printf '%s\n' "$!"
}

# curl stub: logs its own argv to CURL_ARGV_LOG (the leakage check reads
# this) and the header piped to its stdin (-H @-) to CURL_STDIN_LOG
# separately, then answers by which GitHub endpoint is in argv.
# CURL_MINT_FAIL=1 makes the generate-jitconfig call fail closed, as a real
# HTTP error would with curl's -f.
#
# Each DELETE of runner 4242 bumps a counter in DELETE_COUNT_FILE (when
# set), so a scenario can tell a real delete from a second, harmless one.
# CURL_DELETE_SLOW=1 makes the first DELETE touch CURL_DELETE_STARTED_MARKER
# and then really sleep (/bin/sleep, never the stubbed, no-op SLEEP_BIN) for
# CURL_DELETE_SLOW_SECS, opening a window for the test to deliver a real
# signal while the script is blocked inside that call, before answering
# success. CURL_DELETE_SECOND_FAILS=1 makes every DELETE from the second
# call on fail closed (exit 22), as GitHub's 404 on an already-deleted
# runner would with curl's -f. CURL_DELETE_ALWAYS_FAILS=1 makes every DELETE,
# including the first, fail the same way — a JIT runner that already
# deregistered itself after running its one job.
#
# CURL_MINT_SLOW=1 makes the generate-jitconfig call itself touch
# CURL_MINT_SLOW_MARKER and then really sleep for CURL_MINT_SLOW_SECS before
# answering success, opening a window for the test to deliver a real signal
# while the mint call is still in flight.
cat > "$STUBBIN/curl" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "${CURL_ARGV_LOG:-/dev/null}"
header=$(cat)
printf '%s\n' "$header" >> "${CURL_STDIN_LOG:-/dev/null}"
case " $* " in
    *" access_tokens "*|*access_tokens*)
        printf '{"token":"fake-token-AAAA"}'
        ;;
    *generate-jitconfig*)
        printf 'mint\n' >> "${CURL_EVENT_LOG:-/dev/null}"
        if [ "${CURL_MINT_FAIL:-0}" = "1" ]; then
            exit 22
        fi
        if [ "${CURL_MINT_SLOW:-0}" = "1" ]; then
            : > "${CURL_MINT_SLOW_MARKER:-/dev/null}"
            /bin/sleep "${CURL_MINT_SLOW_SECS:-0.5}"
        fi
        printf '{"runner":{"id":4242},"encoded_jit_config":"fake-jit-config-AAAA"}'
        ;;
    *"/actions/runners/4242"*)
        n=0
        if [ -n "${DELETE_COUNT_FILE:-}" ]; then
            n=$(($(cat "$DELETE_COUNT_FILE" 2>/dev/null || echo 0) + 1))
            echo "$n" > "$DELETE_COUNT_FILE"
        fi
        if [ "${CURL_DELETE_SLOW:-0}" = "1" ] && [ "$n" -eq 1 ]; then
            : > "${CURL_DELETE_STARTED_MARKER:-/dev/null}"
            /bin/sleep "${CURL_DELETE_SLOW_SECS:-0.5}"
        fi
        if [ "${CURL_DELETE_ALWAYS_FAILS:-0}" = "1" ]; then
            exit 22  # GitHub's 404, e.g. a JIT runner that already deregistered itself
        fi
        if [ "${CURL_DELETE_SECOND_FAILS:-0}" = "1" ] && [ "$n" -ge 2 ]; then
            exit 22  # GitHub's 404 on an already-deleted runner, as curl -f sees it
        fi
        : # DELETE: no body
        ;;
    *)
        echo "curl stub: unrecognized call: $*" >&2
        exit 99
        ;;
esac
EOF
chmod +x "$STUBBIN/curl"
CURL_BIN="$STUBBIN/curl"

# CURL_ARGV_LOG, CURL_STDIN_LOG, CURL_MINT_FAIL, CURL_MINT_SLOW,
# CURL_MINT_SLOW_SECS, CURL_MINT_SLOW_MARKER, DELETE_COUNT_FILE,
# CURL_DELETE_SLOW, CURL_DELETE_SLOW_SECS, CURL_DELETE_STARTED_MARKER,
# CURL_DELETE_SECOND_FAILS and CURL_DELETE_ALWAYS_FAILS are read by the curl
# stub above as an EXTERNAL PROCESS, not by code running in this shell, so
# they must be exported — an ordinary variable is invisible to it.
CURL_ARGV_LOG="$SCRATCH/curl-argv.log"
CURL_STDIN_LOG="$SCRATCH/curl-stdin.log"
export CURL_ARGV_LOG CURL_STDIN_LOG CURL_MINT_FAIL \
    CURL_MINT_SLOW CURL_MINT_SLOW_SECS CURL_MINT_SLOW_MARKER \
    DELETE_COUNT_FILE CURL_DELETE_SLOW CURL_DELETE_SLOW_SECS \
    CURL_DELETE_STARTED_MARKER CURL_DELETE_SECOND_FAILS CURL_DELETE_ALWAYS_FAILS \
    CURL_EVENT_LOG SLEEP_LOG

# Every scenario below calls `main` through a command substitution, never
# directly. `main` installs `trap _do_cleanup EXIT ...`; a command
# substitution runs in its own subshell, which exits (firing that trap, and
# so the clone's stop/delete) the moment the substitution completes. Calling
# `main` directly in this script's own shell would instead leave that trap
# registered on THIS shell, deferring the fictional "process exit" cleanup
# to when the whole test file finally exits — after later scenarios, and
# after $SCRATCH is already removed.

# === Scenario A: a full successful run =====================================
echo "== full successful run =="
T_LOG="$SCRATCH/t-a.log"
T_STDIN_LOG="$SCRATCH/t-stdin-a.log"
HANDOVER_LOG="$SCRATCH/handover-a.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-a"
# CURL_EVENT_LOG points the curl stub's own "mint" marker at the same file
# the overridden `t` below writes to, so the two processes' writes land in
# one file in real execution order — proving the clone and the boot-wait
# both land before the mint, not just that all three eventually happen.
CURL_EVENT_LOG="$T_LOG"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then
                local cfg=""
                read -r cfg
                printf '%s' "$cfg" >> "$T_STDIN_LOG"
            fi
            return 0
            ;;
        list)
            printf '\n'
            return 0
            ;;
        *)
            return 0
            ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

out=$(main 1 2>&1)
rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"
assert_rc 0 "$rc" "a full successful run exits 0"

t_log=$(cat "$T_LOG")
assert_eq "list --quiet" "$(printf '%s\n' "$t_log" | head -1)" \
    "the startup sweep's listing runs before anything else"
assert_eq "clone ci-base $CLONE1" "$(printf '%s\n' "$t_log" | sed -n '2p')" \
    "the next tart call clones ci-base into the job's own clone"
assert_eq "$CLONE1" "$(cat "$HANDOVER_LOG")" \
    "the clone's name reaches the handover fifo — convivy-ci-boot-agent's own stand-in for this test"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^run ')" \
    "the job loop itself never calls t run any more — booting is convivy-ci-boot-agent's job now"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^exec $CLONE1 true\$")" \
    "the loop waits for the guest agent with t exec true"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i $CLONE1 /bin/bash -c")" \
    "the runner is started in the guest through t exec -i"
guest_cmd=$(printf '%s\n' "$t_log" | grep -- "^exec -i $CLONE1 /bin/bash -c")
assert_eq "1" "$(printf '%s' "$guest_cmd" | grep -cE 'export PATH=[^;]+;.*exec \./run\.sh$')" \
    "the guest command exports a PATH before exec ./run.sh, so the runner and its job steps have /sbin and the Homebrew prefix"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- ' -- ')" \
    "no t exec call the loop makes carries a -- argument (Tart 2.40.1 runs -- as the guest command)"
assert_eq "stop $CLONE1" "$(printf '%s\n' "$t_log" | tail -2 | head -1)" \
    "the clone is stopped before it is deleted"
assert_eq "delete $CLONE1" "$(printf '%s\n' "$t_log" | tail -1)" \
    "the clone is deleted last, whatever the job's result"
assert_eq "fake-jit-config-AAAA" "$(cat "$T_STDIN_LOG")" \
    "the jit config reaches the guest on stdin"

# --- order: the clone is created and boots before the runner is ever
# minted, and the mint happens before the runner starts — the fix for the
# live incident, where a runner was minted before anything had booted, and
# a boot failure then had to delete a runner that never ran a job. ---
clone_line=$(printf '%s\n' "$t_log" | grep -n -- "^clone ci-base $CLONE1\$" | head -1 | cut -d: -f1)
boot_line=$(printf '%s\n' "$t_log" | grep -n -- "^exec $CLONE1 true\$" | head -1 | cut -d: -f1)
mint_line=$(printf '%s\n' "$t_log" | grep -n -- '^mint$' | head -1 | cut -d: -f1)
run_line=$(printf '%s\n' "$t_log" | grep -n -- "^exec -i $CLONE1 /bin/bash -c" | head -1 | cut -d: -f1)
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- '^mint$')" \
    "exactly one mint is recorded"
assert_eq "1" "$([ -n "$clone_line" ] && [ -n "$boot_line" ] && [ -n "$mint_line" ] && [ -n "$run_line" ] \
    && [ "$clone_line" -lt "$boot_line" ] && [ "$boot_line" -lt "$mint_line" ] && [ "$mint_line" -lt "$run_line" ] \
    && echo 1 || echo 0)" \
    "the order is clone, then boot, then mint, then run — the mint happens only once the guest agent has answered"
CURL_EVENT_LOG=""

jwt_sent=$(grep '^Authorization: Bearer ' "$CURL_STDIN_LOG" | head -1 | sed 's/^Authorization: Bearer //')
assert_contains "$jwt_sent" "." "a JWT (header.payload.signature) was piped to curl on stdin"

# --- leakage: none of the secrets appear anywhere but the stdin logs above ---
echo "== no secret reaches a host process's argv or the job log =="
all_argv=$(cat "$CURL_ARGV_LOG"; cat "$T_LOG")
assert_not_contains "$all_argv" "fake-token-AAAA" "the installation token never appears in curl's or t's argv"
assert_not_contains "$all_argv" "fake-jit-config-AAAA" "the jit config never appears in curl's or t's argv"
assert_not_contains "$all_argv" "$jwt_sent" "the JWT never appears in curl's or t's argv"
assert_not_contains "$out" "fake-token-AAAA" "the installation token never appears in the job log"
assert_not_contains "$out" "fake-jit-config-AAAA" "the jit config never appears in the job log"
assert_not_contains "$out" "$jwt_sent" "the JWT never appears in the job log"

# --- _cleanup_runner_id is cleared on the success path without deleting:
# clearing it only after _start_runner returns (never before the call) must
# not turn a normal, uninterrupted run into one that also calls DELETE on
# the runner it just finished using. ---
assert_not_contains "$out" "delete-runner" \
    "a normal successful run never attempts to delete the runner it already started and finished using"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "a normal successful run issues no DELETE call at all"

# === Scenario B: the VM never answers ======================================
# Regression test for the reordered _run_job: a boot failure here must
# never mint a runner at all (the old order minted first, then booted, so
# a boot failure had an already-registered runner it then had to delete —
# see the DELETE assertion this replaces).
echo "== a VM that never answers never mints a runner, and still cleans up the clone =="
T_LOG="$SCRATCH/t-b.log"
T_STDIN_LOG="$SCRATCH/t-stdin-b.log"
HANDOVER_LOG="$SCRATCH/handover-b.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-b"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            return 1  # the guest agent never answers
            ;;
        list)
            printf '\n'
            return 0
            ;;
        *)
            return 0
            ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 ) >/dev/null 2>&1; rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"
assert_rc 1 "$rc" "a VM that never answers exits non-zero"

assert_eq "$CLONE1" "$(cat "$HANDOVER_LOG")" \
    "the clone's name still reaches the handover fifo before the guest-agent wait begins"

t_log=$(cat "$T_LOG")
assert_eq "60" "$(printf '%s\n' "$t_log" | grep -c -- "^exec $CLONE1 true\$")" \
    "the wait loop gives up after 60 tries (five minutes at five seconds each)"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i ")" \
    "the runner is never started in a guest that never answered"
assert_eq "stop $CLONE1" "$(printf '%s\n' "$t_log" | tail -2 | head -1)" \
    "the clone is still stopped"
assert_eq "delete $CLONE1" "$(printf '%s\n' "$t_log" | tail -1)" \
    "the clone is still deleted"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "a boot failure never reaches the mint — no runner is ever registered for a VM that cannot boot"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "with no runner ever minted, there is nothing on GitHub to delete either"

# === Scenario B1: the boot agent never listens =============================
# No reader is started for this fifo, standing in for mac-ci not being
# logged in (convivy-ci-boot-agent, loaded only in mac-ci's own Aqua
# session, never starts). The write in _clone_and_boot blocks forever
# without a reader, so this proves the bound this round built: it is
# killed and logged as a boot failure within _BOOT_HANDOVER_WAIT_TRIES
# tries rather than hanging the job — and, like Scenario B above, this
# boot failure never reaches the mint at all.
echo "== a boot agent that never listens fails within the bound, not by hanging, and never mints =="
T_LOG="$SCRATCH/t-b1.log"
OUT_LOG="$SCRATCH/out-b1.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-b1"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
assert_rc 1 "$rc" "a boot agent that never listens exits non-zero"

out=$(cat "$OUT_LOG")
assert_contains "$out" "failed: boot agent not listening (is mac-ci logged in?)" \
    "the failure names the reason: nobody read the handover fifo"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "a handover that times out never reaches the mint either — this is the same boot failure as Scenario B, just earlier"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "nothing is deleted on GitHub, since nothing was ever minted"

t_log=$(cat "$T_LOG")
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^run ')" \
    "tart run is never called — this is convivy-ci-boot-agent's job, and it never got the clone's name"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^exec ')" \
    "the guest-agent wait never starts — there was never a boot to wait on"
assert_eq "stop $CLONE1" "$(printf '%s\n' "$t_log" | tail -2 | head -1)" \
    "the clone is still stopped"
assert_eq "delete $CLONE1" "$(printf '%s\n' "$t_log" | tail -1)" \
    "the clone is still deleted"

# === Scenario C: a mint failure ============================================
# The clone must already exist and have booted by the time this mint is
# attempted (the new order) — the guest agent answers on the first try
# below so the flow reaches the mint at all, where CURL_MINT_FAIL then
# fails it closed.
echo "== a mint failure stops and deletes the clone it already booted, without registering a runner =="
T_LOG="$SCRATCH/t-c.log"
HANDOVER_LOG="$SCRATCH/handover-c.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
CURL_MINT_FAIL=1
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-c"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec) return 0 ;;  # the guest agent answers — the boot succeeds
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 ) >/dev/null 2>&1; rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"
assert_rc 1 "$rc" "a mint failure exits non-zero"

t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^clone ci-base $CLONE1\$")" \
    "the clone is created and boots before the mint is ever attempted"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i $CLONE1 /bin/bash -c")" \
    "the runner is never started — the mint that would have produced its jit config failed"
assert_eq "stop $CLONE1" "$(printf '%s\n' "$t_log" | tail -2 | head -1)" \
    "the clone is stopped even though the mint failed"
assert_eq "delete $CLONE1" "$(printf '%s\n' "$t_log" | tail -1)" \
    "the clone is deleted even though the mint failed"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "nothing is deleted on GitHub — no runner was ever registered, since the mint itself is what failed"

CURL_MINT_FAIL=0

# === Scenario C1: a TERM signal during the mint call itself ================
# Round 3's held-signal fix: the INT/TERM/HUP traps are replaced with ones
# that only record the signal (see _hold_signal_traps) from just before
# _generate_jitconfig is called, so a signal arriving while that call is
# still in flight — before any runner is even registered — does not fire
# cleanup mid-call. It is only honoured once the held section reaches its
# own end (_restore_signal_traps), by which point the mint has succeeded
# and the runner is known. This drives a real signal into the mint call
# itself: CURL_MINT_SLOW makes the generate-jitconfig request mark a
# started-marker and really sleep before answering, giving the test a
# window to deliver SIGTERM while curl is still blocked on that call. The
# clone already exists and has already booted by this point (the new
# order), so the trap cleans that up too, in addition to the runner.
echo "== a TERM signal during the mint call itself deletes the runner once the mint returns, and the clone it already booted =="
T_LOG="$SCRATCH/t-c1.log"
OUT_LOG="$SCRATCH/out-c1.log"
HANDOVER_LOG="$SCRATCH/handover-c1.log"
STARTED_MARKER="$SCRATCH/curl-mint-started-c1"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"; rm -f "$STARTED_MARKER"
CURL_MINT_FAIL=0
CURL_MINT_SLOW=1
CURL_MINT_SLOW_SECS=0.5
CURL_MINT_SLOW_MARKER="$STARTED_MARKER"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-c1"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec) return 0 ;;  # the guest agent answers — the boot succeeds
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

main 1 >"$OUT_LOG" 2>&1 &
sig_pid=$!

sig_tries=0
while [ ! -e "$STARTED_MARKER" ]; do
    sig_tries=$((sig_tries + 1))
    if [ "$sig_tries" -gt 100 ]; then
        echo "  FAIL: setup: the mint call never started"
        break
    fi
    sleep 0.05
done

kill -TERM "$sig_pid"
wait "$sig_pid"
sig_rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 143 "$sig_rc" "a TERM signal during the mint call itself ends the process with exit 143"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^clone ci-base $CLONE1\$")" \
    "the clone is created and boots before the mint the signal lands inside of"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i $CLONE1 /bin/bash -c")" \
    "the runner is never started — the signal lands during the mint, before _start_runner is ever reached"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^stop $CLONE1\$")" \
    "the clone is stopped by the trap even though no job ever ran"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is deleted by the trap"
assert_eq "1" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "runner 4242 is deleted exactly once, once the mint call the signal landed inside of returns"
assert_eq "1" "$(grep -c -- '/actions/runners/4242' "$CURL_ARGV_LOG")" \
    "the one delete targets runner 4242 by its id"

CURL_MINT_SLOW=0

# === Scenario C1b: a TERM signal while runner.id is being read =============
# Same held-signal window as C1, moved one step later: the signal lands
# after the mint call has already returned successfully but before the
# runner.id extraction (also inside the held section) has finished. Unlike
# Scenario C2 below, this extraction SUCCEEDS once it resumes — PLUTIL_BIN
# is a stub that marks it has started, really sleeps, and then delegates to
# the real plutil, so runner.id is read normally and the rest of the held
# section (the encoded_jit_config extraction and the _cleanup_runner_id
# assignment) runs to completion before the recorded signal is honoured.
echo "== a TERM signal while runner.id is being read deletes the already-registered runner and the already-booted clone =="
T_LOG="$SCRATCH/t-c1b.log"
OUT_LOG="$SCRATCH/out-c1b.log"
HANDOVER_LOG="$SCRATCH/handover-c1b.log"
STARTED_MARKER="$SCRATCH/plutil-started-c1b"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"; rm -f "$STARTED_MARKER"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-c1b"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec) return 0 ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

cat > "$STUBBIN/plutil-slow-runnerid" <<EOF
#!/bin/bash
case "\$*" in
    *runner.id*)
        : > "$STARTED_MARKER"
        /bin/sleep 0.5
        ;;
esac
exec /usr/bin/plutil "\$@"
EOF
chmod +x "$STUBBIN/plutil-slow-runnerid"
PLUTIL_BIN_SAVED="$PLUTIL_BIN"
PLUTIL_BIN="$STUBBIN/plutil-slow-runnerid"

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

main 1 >"$OUT_LOG" 2>&1 &
sig_pid=$!

sig_tries=0
while [ ! -e "$STARTED_MARKER" ]; do
    sig_tries=$((sig_tries + 1))
    if [ "$sig_tries" -gt 100 ]; then
        echo "  FAIL: setup: the runner.id extraction never started"
        break
    fi
    sleep 0.05
done

kill -TERM "$sig_pid"
wait "$sig_pid"
sig_rc=$?
PLUTIL_BIN="$PLUTIL_BIN_SAVED"
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 143 "$sig_rc" "a TERM signal while runner.id is being read ends the process with exit 143"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^clone ci-base $CLONE1\$")" \
    "the clone is created and boots before the mint the signal lands inside of"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^stop $CLONE1\$")" \
    "the clone is stopped by the trap"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is deleted by the trap"
assert_eq "1" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "runner 4242 is deleted exactly once"
assert_eq "1" "$(grep -c -- '/actions/runners/4242' "$CURL_ARGV_LOG")" \
    "the one delete targets runner 4242 by its id"

# === Scenario C2: a TERM signal while the jit config is being read =========
# Regression test: _cleanup_runner_id used to be assigned only after BOTH
# the runner.id AND the encoded_jit_config extractions succeeded. A signal
# landing after a successful runner.id read but before that assignment —
# which, since the assignment ran only after the encoded_jit_config
# extraction, includes the whole time that second plutil call is running —
# found _cleanup_runner_id still empty, so the trap skipped its delete and
# left runner 4242 registered on GitHub with no job ever started. This
# drives a real signal into exactly that window: PLUTIL_BIN is overridden
# to a stub that, only for the encoded_jit_config extraction, marks that it
# has started and then really sleeps before the extraction itself fails
# (plutil -extract on an unreadable field is itself a failure, as it would
# be in production for any malformed response), giving the test a window
# to deliver SIGTERM while runner.id is already known but the jit config is
# not. No clone exists yet at this point in `_run_job`, so a correct run
# deletes the runner and nothing else.
echo "== a TERM signal while the jit config is being read deletes the already-registered runner and the already-booted clone =="
T_LOG="$SCRATCH/t-c2.log"
OUT_LOG="$SCRATCH/out-c2.log"
HANDOVER_LOG="$SCRATCH/handover-c2.log"
STARTED_MARKER="$SCRATCH/plutil-started-c2"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"; rm -f "$STARTED_MARKER"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-c2"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec) return 0 ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

cat > "$STUBBIN/plutil-slow-jitconfig" <<EOF
#!/bin/bash
case "\$*" in
    *encoded_jit_config*)
        : > "$STARTED_MARKER"
        /bin/sleep 0.5
        exit 1  # the extraction itself fails, as it would on a malformed response
        ;;
esac
exec /usr/bin/plutil "\$@"
EOF
chmod +x "$STUBBIN/plutil-slow-jitconfig"
PLUTIL_BIN_SAVED="$PLUTIL_BIN"
PLUTIL_BIN="$STUBBIN/plutil-slow-jitconfig"

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

main 1 >"$OUT_LOG" 2>&1 &
sig_pid=$!

sig_tries=0
while [ ! -e "$STARTED_MARKER" ]; do
    sig_tries=$((sig_tries + 1))
    if [ "$sig_tries" -gt 100 ]; then
        echo "  FAIL: setup: the encoded_jit_config extraction never started"
        break
    fi
    sleep 0.05
done

kill -TERM "$sig_pid"
wait "$sig_pid"
sig_rc=$?
PLUTIL_BIN="$PLUTIL_BIN_SAVED"
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 143 "$sig_rc" "a TERM signal while the jit config is being read ends the process with exit 143"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^clone ci-base $CLONE1\$")" \
    "the clone is created and boots before the mint the signal lands inside of"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^stop $CLONE1\$")" \
    "the clone is stopped by the trap"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is deleted by the trap"
assert_eq "1" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "runner 4242 is deleted exactly once, even though the signal landed before the jit config was ever read"
assert_eq "1" "$(grep -c -- '/actions/runners/4242' "$CURL_ARGV_LOG")" \
    "the one delete targets runner 4242 by its id"

# === Scenario D: a TERM signal during the boot-wait loop ===================
# Regression test: a trapped signal in bash runs its handler and then
# RESUMES the interrupted script, so `trap _do_cleanup EXIT INT TERM HUP`
# alone (no exit in the handler) would let `_clone_and_boot`'s wait loop
# keep polling a clone `_do_cleanup` already deleted, and the process would
# only end once the loop's own 60 tries ran out — not promptly on signal.
# The boot-wait loop runs before the mint (the new order), so unlike C1/
# C1b/C2 above, no runner is ever registered here — only the clone is
# cleaned up.
echo "== a TERM signal during the boot-wait loop ends the run promptly, cleans up the clone, and never mints =="
T_LOG="$SCRATCH/t-d.log"
OUT_LOG="$SCRATCH/out-d.log"
HANDOVER_LOG="$SCRATCH/handover-d.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-d"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            return 1  # the guest agent never answers — stays in the boot-wait loop
            ;;
        list)
            printf '\n'
            return 0
            ;;
        *)
            return 0
            ;;
    esac
}

# A real, short sleep for this scenario only: the suite's default SLEEP_BIN
# stub (above) is a no-op and returns instantly, which would let all 60
# tries in the boot-wait loop finish before a `kill -TERM` sent from this
# same script could ever land inside the window it is meant to interrupt.
cat > "$STUBBIN/sleep-real" <<'EOF'
#!/bin/bash
exec /bin/sleep 1
EOF
chmod +x "$STUBBIN/sleep-real"
SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real"

start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

main 1 >"$OUT_LOG" 2>&1 &
sig_pid=$!

# Wait for the first boot-wait attempt to be logged, so the signal lands
# inside the loop rather than before `main` has even reached it.
sig_tries=0
while ! grep -q -- "^exec $CLONE1 true\$" "$T_LOG" 2>/dev/null; do
    sig_tries=$((sig_tries + 1))
    if [ "$sig_tries" -gt 50 ]; then
        echo "  FAIL: setup: the boot-wait loop never started"
        break
    fi
    sleep 0.1
done

kill -TERM "$sig_pid"
wait "$sig_pid"
sig_rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 143 "$sig_rc" "a TERM signal during the boot-wait loop ends the process with exit 143"

t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^stop $CLONE1\$")" \
    "the clone is stopped before the process ends"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is deleted before the process ends"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "the mint is never reached — the signal lands in the boot-wait loop, which runs before the mint in the new order"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "nothing is deleted on GitHub, since no runner was ever registered"

# === Scenario E (removed): a TERM signal during the boot-failure branch's
# explicit _delete_runner call no longer has anything to exercise. That
# call existed only because the old order minted a runner BEFORE booting,
# so a boot failure had to delete an already-registered runner itself.
# With boot now running before the mint, a boot failure never registers a
# runner in the first place (see Scenario B/B1 above) — there is no
# explicit delete call left in that branch to race a signal against, and
# the clone-only cleanup a signal there now exercises is already covered by
# Scenario D above.
# === Scenario F: a TERM signal just before the runner starts, job completes
# Round 3's second fix: _cleanup_runner_id is no longer cleared before
# _start_runner is called — only after it returns. Bash defers a trap until
# the foreground job pipeline returns, so a signal landing anywhere during
# _start_runner's own pipeline (including right as it starts) is not acted
# on until that pipeline — the job itself — finishes. This drives a real
# signal into that window: the stubbed `t exec -i` marks a started-marker
# and really sleeps, simulating the job running, then returns success as it
# would for a job that actually completed. By the time the deferred trap
# fires, the JIT runner has already deregistered itself after its one job,
# so GitHub answers the trap's DELETE with a 404 (CURL_DELETE_ALWAYS_FAILS);
# _delete_runner logs that as a failure and every caller already discards
# the return value.
echo "== a TERM signal just before the runner starts, with the job completing, exits 143 and leaves only a logged 404 =="
T_LOG="$SCRATCH/t-f.log"
OUT_LOG="$SCRATCH/out-f.log"
HANDOVER_LOG="$SCRATCH/handover-f.log"
STARTED_MARKER="$SCRATCH/t-exec-started-f"
DELETE_COUNT_FILE="$SCRATCH/delete-count-f"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$DELETE_COUNT_FILE"; : > "$HANDOVER_LOG"; rm -f "$STARTED_MARKER"
CURL_MINT_FAIL=0
CURL_DELETE_ALWAYS_FAILS=1
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-f"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then
                local cfg=""
                read -r cfg
                : > "$STARTED_MARKER"
                /bin/sleep 0.5
            fi
            return 0  # the job ran and the guest's run.sh exited 0
            ;;
        list)
            printf '\n'
            return 0
            ;;
        *)
            return 0
            ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

main 1 >"$OUT_LOG" 2>&1 &
sig_pid=$!

sig_tries=0
while [ ! -e "$STARTED_MARKER" ]; do
    sig_tries=$((sig_tries + 1))
    if [ "$sig_tries" -gt 100 ]; then
        echo "  FAIL: setup: the runner never started in the guest"
        break
    fi
    sleep 0.05
done

kill -TERM "$sig_pid"
wait "$sig_pid"
sig_rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 143 "$sig_rc" \
    "a TERM signal just before the runner starts, with the job running to completion, ends the process with exit 143"

t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i $CLONE1 /bin/bash -c")" \
    "the runner still started in the guest and ran to completion despite the signal"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^stop $CLONE1\$")" \
    "the clone is still stopped by the trap"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is still deleted by the trap"

delete_count=$(cat "$DELETE_COUNT_FILE")
assert_eq "1" "$delete_count" \
    "exactly one DELETE reaches the stub: the trap's own cleanup, since the job already ran to completion and nothing cleared _cleanup_runner_id before the call"
assert_eq "1" "$(grep -c -- 'step=delete-runner' "$OUT_LOG")" \
    "the one delete attempt is logged"
assert_contains "$(grep -- 'step=delete-runner' "$OUT_LOG")" "failed" \
    "the delete attempt fails — a 404, since the JIT runner already deregistered itself after the job ran — and nothing beyond that logged failure results"
assert_contains "$(grep -- 'step=delete-runner' "$OUT_LOG")" "runner 4242" \
    "the one delete attempt targets runner 4242"

CURL_DELETE_ALWAYS_FAILS=0

# === Scenario G: the boot handover group does not exist =====================
# Regression test for the live incident: this host had no group named
# mac-ci, so the fifo's chgrp failed silently and every job after it
# minted a runner, booted nothing, and deleted the runner again. main now
# refuses outright, before sweeping or minting anything, when $BOOT_GROUP
# does not exist.
echo "== main refuses to run at all when the boot handover group does not exist =="
T_LOG="$SCRATCH/t-g.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"
: > "$T_LOG"
SLEEP_LOG="$SCRATCH/sleep-g.log"
export SLEEP_LOG
: > "$SLEEP_LOG"

cat > "$STUBBIN/dscl-fail" <<'EOF'
#!/bin/bash
exit 1
EOF
chmod +x "$STUBBIN/dscl-fail"
DSCL_BIN_SAVED="$DSCL_BIN"
DSCL_BIN="$STUBBIN/dscl-fail"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

out=$(main 1 2>&1); rc=$?
DSCL_BIN="$DSCL_BIN_SAVED"
assert_rc 1 "$rc" "main exits nonzero when the boot group does not exist"
assert_contains "$out" "refused: group $BOOT_GROUP does not exist" \
    "the refusal names the missing group"
assert_eq "1" "$(grep -c -- "^$_REFUSAL_PAUSE_SECONDS\$" "$SLEEP_LOG")" \
    "main pauses for the refusal interval rather than exiting and letting the LaunchDaemon's KeepAlive restart it instantly"
assert_eq "" "$(cat "$T_LOG")" \
    "nothing is swept, cloned, or otherwise touched through tart"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "the mint is never called"

SLEEP_LOG=""

# === Scenario H: _ensure_boot_fifo cannot chgrp the handover fifo ==========
# Regression test for the same live incident, one step later: the group
# exists (DSCL_BIN succeeds) but the chgrp itself fails — exactly what
# happened live, where chgrp's own failure went unchecked. main must never
# reach the mint when _ensure_boot_fifo fails.
echo "== a chgrp failure in _ensure_boot_fifo refuses to mint =="
T_LOG="$SCRATCH/t-h.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"
: > "$T_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-h"
SLEEP_LOG="$SCRATCH/sleep-h.log"
export SLEEP_LOG
: > "$SLEEP_LOG"

cat > "$STUBBIN/chgrp-fail" <<'EOF'
#!/bin/bash
exit 1
EOF
chmod +x "$STUBBIN/chgrp-fail"
CHGRP_BIN_SAVED_H="$CHGRP_BIN"
CHGRP_BIN="$STUBBIN/chgrp-fail"

t() {
    # _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
    # (CQ-729) carries a multi-line script as its argument, and five lines of
    # its own data (the port list and the host's own addresses) on stdin. Every
    # scenario below predates that call and has no isolation behaviour of
    # its own to exercise — the dedicated isolation-check scenarios near the
    # end of this file do that, with their own `t`. Logging "$*" raw here, as
    # every other call below does, would splice embedded newlines into this
    # scenario's single-line-per-call $T_LOG and corrupt every line-position
    # assertion in this file, and falling through to the generic "exec -i"
    # branch below would consume only the FIRST of the five stdin lines and
    # log it to $T_STDIN_LOG, contaminating the runner-start assertions that
    # read that file. So this logs a fixed marker, deliberately NOT matching
    # "/bin/bash -c" (every existing assertion's own grep prefix for
    # _start_runner's call), consumes all five lines, and returns — a
    # trivial, unconditional pass, the same as every scenario below already
    # assumed of this call before it had any behaviour to stub.
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                local _isol_discard=""
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                read -r _isol_discard
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

( main 1 ) >/dev/null 2>&1; rc=$?
CHGRP_BIN="$CHGRP_BIN_SAVED_H"
assert_rc 1 "$rc" "main exits nonzero when the handover fifo's chgrp fails"
assert_eq "list --quiet" "$(cat "$T_LOG")" \
    "the startup sweep still runs, but nothing is ever cloned — the only tart call is the sweep's own listing"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "the mint is never called when the handover fifo cannot be set up"
assert_eq "1" "$(grep -c -- "^$_REFUSAL_PAUSE_SECONDS\$" "$SLEEP_LOG")" \
    "main pauses for the refusal interval here too, the same as when the boot group is missing"

SLEEP_LOG=""

# === The startup sweep touches only this slot's clones =====================
echo "== the startup sweep deletes only this slot's ci-<slot>-* clones =="
SWEEP_LOG="$SCRATCH/t-sweep.log"
: > "$SWEEP_LOG"

t() {
    printf '%s\n' "$*" >> "$SWEEP_LOG"
    case "$1" in
        list)
            printf 'ci-1-100\nci-1-200\nci-2-300\nci-base\n'
            return 0
            ;;
        *)
            return 0
            ;;
    esac
}

_sweep_stale_clones 1
sweep_log=$(cat "$SWEEP_LOG")
assert_eq "1" "$(printf '%s\n' "$sweep_log" | grep -c -- '^delete ci-1-100$')" \
    "the sweep deletes this slot's first stale clone"
assert_eq "1" "$(printf '%s\n' "$sweep_log" | grep -c -- '^delete ci-1-200$')" \
    "the sweep deletes this slot's second stale clone"
assert_eq "0" "$(printf '%s\n' "$sweep_log" | grep -c -- '^delete ci-2-300$')" \
    "the sweep never deletes the other slot's clone"
assert_eq "0" "$(printf '%s\n' "$sweep_log" | grep -c -- '^delete ci-base$')" \
    "the sweep never deletes ci-base"

# === _ensure_boot_fifo creates the handover fifo with mode 0640 ============
echo "== _ensure_boot_fifo creates the handover fifo with mode 0640 =="
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-mode-test"
_ensure_boot_fifo 1
fifo_path=$(_boot_fifo_path 1)
assert_eq "1" "$([ -p "$fifo_path" ] && echo 1 || echo 0)" \
    "a fifo exists at the expected per-slot path"
fifo_mode=$(stat -f '%Lp' "$fifo_path" 2>/dev/null || stat -c '%a' "$fifo_path" 2>/dev/null)
assert_eq "640" "$fifo_mode" \
    "the handover fifo is created with mode 0640"

# === _ensure_boot_fifo leaves a correct fifo in place, and recreates a
# wrong one =================================================================
# STAT_BIN and CHGRP_BIN are stubbed for this block only: these tests run as
# a non-root developer, so a fifo they create is never really owned by
# root:$BOOT_GROUP, and a real chgrp to $BOOT_GROUP would fail here. The
# stat stub reports $STAT_STUB_OWNER/$STAT_STUB_GROUP/$STAT_STUB_MODE
# instead of the path's real metadata (defaulting to the correct shape), so
# the scenarios below drive _ensure_boot_fifo's own already-correct/
# mismatch branches directly rather than depending on real ownership this
# test cannot have.
echo "== _ensure_boot_fifo leaves a correct fifo in place and recreates a wrong one =="
cat > "$STUBBIN/stat-ensure" <<EOF
#!/bin/bash
case "\$2" in
    %Su) printf '%s\n' "\${STAT_STUB_OWNER:-root}" ;;
    %Sg) printf '%s\n' "\${STAT_STUB_GROUP:-$BOOT_GROUP}" ;;
    %Lp) printf '%s\n' "\${STAT_STUB_MODE:-640}" ;;
esac
EOF
chmod +x "$STUBBIN/stat-ensure"
export STAT_STUB_OWNER STAT_STUB_GROUP STAT_STUB_MODE
STAT_BIN_SAVED="$STAT_BIN"
STAT_BIN="$STUBBIN/stat-ensure"
STAT_STUB_OWNER=root
STAT_STUB_GROUP="$BOOT_GROUP"
STAT_STUB_MODE=640

# -- a second call on an already-correct fifo leaves the same inode, so a
# reader already blocked on it (convivy-ci-boot-agent, across jobs) is still
# served instead of being stranded on an unlinked fifo. --
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-idempotent"
_ensure_boot_fifo 1
fifo_path=$(_boot_fifo_path 1)
inode_before=$(stat -f '%i' "$fifo_path" 2>/dev/null || stat -c '%i' "$fifo_path" 2>/dev/null)
out=$(_ensure_boot_fifo 1 2>&1)
inode_after=$(stat -f '%i' "$fifo_path" 2>/dev/null || stat -c '%i' "$fifo_path" 2>/dev/null)
assert_eq "$inode_before" "$inode_after" \
    "a second call on an already-correct fifo leaves the same inode in place"
assert_not_contains "$out" "recreating" \
    "a second call on an already-correct fifo never recreates it"
assert_contains "$out" "dir: " \
    "a second call still logs the directory's real permissions, correct or not"
assert_contains "$out" "fifo: " \
    "a second call still logs the fifo's real permissions"

# -- a regular file at the path is replaced by a fifo --
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-replace-file"
"$MKDIR_BIN" -p "$BOOT_FIFO_DIR"
fifo_path=$(_boot_fifo_path 1)
printf 'not a fifo\n' > "$fifo_path"
out=$(_ensure_boot_fifo 1 2>&1)
assert_eq "1" "$([ -p "$fifo_path" ] && echo 1 || echo 0)" \
    "a regular file at the fifo's path is replaced by a fifo"
assert_contains "$out" "recreating: not a fifo" \
    "the replacement is logged, naming why"

# -- a fifo with the wrong mode is recreated --
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-wrong-mode"
_ensure_boot_fifo 1
fifo_path=$(_boot_fifo_path 1)
inode_before=$(stat -f '%i' "$fifo_path" 2>/dev/null || stat -c '%i' "$fifo_path" 2>/dev/null)
STAT_STUB_MODE=600
out=$(_ensure_boot_fifo 1 2>&1)
STAT_STUB_MODE=640
inode_after=$(stat -f '%i' "$fifo_path" 2>/dev/null || stat -c '%i' "$fifo_path" 2>/dev/null)
assert_eq "1" "$([ -p "$fifo_path" ] && echo 1 || echo 0)" \
    "a fifo with the wrong mode is still a fifo after the call"
assert_contains "$out" "recreating: mode is 600, not 640" \
    "the recreation is logged, naming why"
assert_eq "1" "$([ "$inode_before" != "$inode_after" ] && echo 1 || echo 0)" \
    "the wrong-mode fifo is actually replaced with a new one, not left in place"

STAT_BIN="$STAT_BIN_SAVED"

# === Host isolation check scenarios (CQ-729) ================================
# _check_host_isolation's own `t exec -i $clone /bin/bash -c $script` call
# cannot run against a real clone here — the suite has no VM. These four
# scenarios rewrite the script's three absolute guest tool paths
# (/sbin/route, /sbin/ifconfig, /usr/bin/curl) to stubs below and run the
# REAL script text with /bin/bash, so the production script's own
# guest-side logic executes for real; only the tools it calls are
# substituted. Every address below is a documentation-range synthetic (RFC
# 5737 TEST-NET-1 192.0.2.0/24, TEST-NET-3 203.0.113.0/24, RFC 3849
# 2001:db8::/32), never a real host's LAN, router or tailnet address — the
# LAN/router/tailnet fields below come from the suite's own default
# $HOST_ISOLATION_CONF, set up above, which is already this same
# documentation range.
echo "== host isolation check (CQ-729) =="

cat > "$STUBBIN/lsof-isolation" <<'EOF'
#!/bin/bash
cat <<'LSOF'
COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME
proc 1 root 3u IPv4 0x1 0t0 TCP *:4321 (LISTEN)
LSOF
EOF
chmod +x "$STUBBIN/lsof-isolation"

# guest-route-ok: a synthetic default gateway, in the shape `/sbin/route -n
# get default` prints on macOS (the real guest-side command this stub
# replaces).
cat > "$STUBBIN/guest-route-ok" <<'EOF'
#!/bin/bash
echo "   gateway: 203.0.113.1"
EOF
chmod +x "$STUBBIN/guest-route-ok"

# guest-route-none: no default route at all — the clone's own probes, which
# the check builds from the gateway address, cannot be formed.
cat > "$STUBBIN/guest-route-none" <<'EOF'
#!/bin/bash
exit 0
EOF
chmod +x "$STUBBIN/guest-route-none"

cat > "$STUBBIN/guest-ifconfig-linklocal" <<'EOF'
#!/bin/bash
echo "inet6 fe80::1234 prefixlen 64 scopeid 0x4"
EOF
chmod +x "$STUBBIN/guest-ifconfig-linklocal"

cat > "$STUBBIN/guest-ifconfig-global" <<'EOF'
#!/bin/bash
echo "inet6 2001:db8::1 prefixlen 64 scopeid 0x4"
EOF
chmod +x "$STUBBIN/guest-ifconfig-global"

# guest-ifconfig-fail: exits non-zero and prints nothing — a missing or
# broken ifconfig. Round 1's fail-closed fix: this must refuse, the same as
# a non-link-local IPv6 address, never pass on empty output.
cat > "$STUBBIN/guest-ifconfig-fail" <<'EOF'
#!/bin/bash
exit 7
EOF
chmod +x "$STUBBIN/guest-ifconfig-fail"

# guest-ifconfig-empty: exits 0 but prints nothing at all — not even the
# loopback interface a working ifconfig always reports. Round 1's other
# fail-closed case: empty output must refuse exactly like a failing exit
# status, not read the same as "no global IPv6 address found".
cat > "$STUBBIN/guest-ifconfig-empty" <<'EOF'
#!/bin/bash
exit 0
EOF
chmod +x "$STUBBIN/guest-ifconfig-empty"

# guest-curl: every probe times out with no connection (curl exit 28,
# connect time "0.000000") unless its target contains
# $GUEST_CURL_REACHABLE, in which case it reports a real connection.
cat > "$STUBBIN/guest-curl" <<'EOF'
#!/bin/bash
url=""
for url in "$@"; do :; done
if [ -n "${GUEST_CURL_REACHABLE:-}" ]; then
    case "$url" in
        *"$GUEST_CURL_REACHABLE"*)
            printf '0.001234'
            exit 0
            ;;
    esac
fi
printf '0.000000'
exit 28
EOF
chmod +x "$STUBBIN/guest-curl"

# guest-curl-logging: like guest-curl above (every probe times out with no
# connection), but also appends its URL argument to
# $GUEST_CURL_TARGET_LOG — scenario (e) below's own record of exactly which
# targets were probed.
cat > "$STUBBIN/guest-curl-logging" <<'EOF'
#!/bin/bash
url=""
for url in "$@"; do :; done
printf '%s\n' "$url" >> "${GUEST_CURL_TARGET_LOG:-/dev/null}"
printf '0.000000'
exit 28
EOF
chmod +x "$STUBBIN/guest-curl-logging"

# lsof-isolation-multi: three non-loopback listening ports — scenario (e)
# below's regression test for the stdin-framing bug (a single `read -r
# ports` on the guest side could only ever see the first of several
# listening ports, and every field after it then shifted).
cat > "$STUBBIN/lsof-isolation-multi" <<'EOF'
#!/bin/bash
cat <<'LSOF'
COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME
proc 1 root 3u IPv4 0x1 0t0 TCP *:22 (LISTEN)
proc 2 root 4u IPv4 0x2 0t0 TCP *:4321 (LISTEN)
proc 3 root 5u IPv4 0x3 0t0 TCP *:8080 (LISTEN)
LSOF
EOF
chmod +x "$STUBBIN/lsof-isolation-multi"

# lsof-isolation-empty: the header row only, no listening port at all —
# _host_listening_ports reports this as empty output, which
# _check_host_isolation already refuses on (see its own zero-ports branch).
cat > "$STUBBIN/lsof-isolation-empty" <<'EOF'
#!/bin/bash
cat <<'LSOF'
COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME
LSOF
EOF
chmod +x "$STUBBIN/lsof-isolation-empty"

# _isolation_guest_run <script> <route-stub> <ifconfig-stub> [<curl-stub>] —
# rewrites the script's three absolute guest tool paths to the stubs given
# (curl defaulting to guest-curl) and runs it with THIS shell's own stdin
# (the pipe from _check_host_isolation's call site), standing in for a real
# guest clone.
_isolation_guest_run() {
    local rewritten="" curl_stub=${4:-$STUBBIN/guest-curl}
    rewritten=$(printf '%s' "$1" | sed \
        -e "s#/sbin/route#$2#g" \
        -e "s#/sbin/ifconfig#$3#g" \
        -e "s#/usr/bin/curl#$curl_stub#g")
    /bin/bash -c "$rewritten"
}

# --- (a) a planted, reachable probe target refuses, deletes the clone, and
# never reaches the runner-registration path ---
echo "-- a reachable probe target refuses and never registers a runner --"
T_LOG="$SCRATCH/t-isol-a.log"
OUT_LOG="$SCRATCH/out-isol-a.log"
HANDOVER_LOG="$SCRATCH/handover-isol-a.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-a"
LSOF_BIN="$STUBBIN/lsof-isolation"
GUEST_CURL_REACHABLE="203.0.113.1:4321"
export GUEST_CURL_REACHABLE

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-linklocal"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then local cfg=""; read -r cfg; fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"
GUEST_CURL_REACHABLE=""

assert_rc 1 "$rc" "a reachable host probe target makes the run exit non-zero"
out=$(cat "$OUT_LOG")
assert_contains "$out" "step=isolation-probe" "the isolation failure is logged"
assert_contains "$out" "FAIL target=203.0.113.1:4321" \
    "the failing row names its target and port"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "a failed isolation check never reaches the mint"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "nothing is deleted on GitHub — no runner was ever registered"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^stop $CLONE1\$")" \
    "the clone is stopped"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is deleted"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i $CLONE1 /bin/bash -c")" \
    "the runner is never started"

# --- (b) a guest with a global IPv6 address refuses the same way ---
echo "-- a guest holding a non-link-local IPv6 address refuses --"
T_LOG="$SCRATCH/t-isol-b.log"
OUT_LOG="$SCRATCH/out-isol-b.log"
HANDOVER_LOG="$SCRATCH/handover-isol-b.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-b"
LSOF_BIN="$STUBBIN/lsof-isolation"

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-global"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then local cfg=""; read -r cfg; fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 1 "$rc" "a guest with a global IPv6 address makes the run exit non-zero"
out=$(cat "$OUT_LOG")
assert_contains "$out" "FAIL ipv6 addr=2001:db8::1" \
    "the failure names the IPv6 address found"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "the mint is never reached"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is deleted"

# --- (b1) ifconfig exits non-zero: round 1's fail-closed fix. The old
# code piped ifconfig straight into awk and never checked ifconfig's own
# exit status, so a failing or missing ifconfig produced empty awk output —
# read the same as "no global IPv6 address" — and passed. ---
echo "-- a guest whose ifconfig exits non-zero refuses, instead of reading as no IPv6 address --"
T_LOG="$SCRATCH/t-isol-b1.log"
OUT_LOG="$SCRATCH/out-isol-b1.log"
HANDOVER_LOG="$SCRATCH/handover-isol-b1.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-b1"
LSOF_BIN="$STUBBIN/lsof-isolation"

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-fail"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then local cfg=""; read -r cfg; fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 1 "$rc" "a guest whose ifconfig exits non-zero makes the run exit non-zero"
out=$(cat "$OUT_LOG")
assert_contains "$out" "FAIL ifconfig-unavailable" \
    "the failure names ifconfig as the cause, naming its own exit status"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "a failing ifconfig never reaches the mint — no runner is minted"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "nothing is deleted on GitHub — no runner was ever registered"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is still deleted"

# --- (b2) ifconfig exits 0 but prints nothing: the other fail-open case —
# a working ifconfig always prints at least the loopback interface, so
# empty output is itself evidence the command did not really run. ---
echo "-- a guest whose ifconfig prints nothing at all refuses, instead of reading as no IPv6 address --"
T_LOG="$SCRATCH/t-isol-b2.log"
OUT_LOG="$SCRATCH/out-isol-b2.log"
HANDOVER_LOG="$SCRATCH/handover-isol-b2.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-b2"
LSOF_BIN="$STUBBIN/lsof-isolation"

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-empty"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then local cfg=""; read -r cfg; fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 1 "$rc" "a guest whose ifconfig prints nothing at all makes the run exit non-zero"
out=$(cat "$OUT_LOG")
assert_contains "$out" "FAIL ifconfig-unavailable" \
    "the failure names ifconfig as the cause even though it exited 0"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "an empty ifconfig never reaches the mint — no runner is minted"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "nothing is deleted on GitHub — no runner was ever registered"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is still deleted"

# --- (c) a probe that cannot be run at all refuses closed ---
echo "-- a clone with no default gateway (the probes cannot even be built) refuses --"
T_LOG="$SCRATCH/t-isol-c.log"
OUT_LOG="$SCRATCH/out-isol-c.log"
HANDOVER_LOG="$SCRATCH/handover-isol-c.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-c"
LSOF_BIN="$STUBBIN/lsof-isolation"

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-none" "$STUBBIN/guest-ifconfig-linklocal"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then local cfg=""; read -r cfg; fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 1 "$rc" "a clone with no default gateway makes the run exit non-zero"
out=$(cat "$OUT_LOG")
assert_contains "$out" "FAIL no-default-gateway" \
    "the failure names why the check could not run"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "the mint is never reached"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone is deleted"

# --- (d) every probe failing to connect — real isolation — proceeds to
# registration exactly as before ---
echo "-- every probe failing to connect (real isolation held) proceeds exactly as before --"
T_LOG="$SCRATCH/t-isol-d.log"
T_STDIN_LOG="$SCRATCH/t-stdin-isol-d.log"
HANDOVER_LOG="$SCRATCH/handover-isol-d.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-d"
LSOF_BIN="$STUBBIN/lsof-isolation"

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-linklocal"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then
                local cfg=""
                read -r cfg
                printf '%s' "$cfg" >> "$T_STDIN_LOG"
            fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

out=$(main 1 2>&1)
rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"
assert_rc 0 "$rc" "with isolation holding, the run still exits 0"

t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i $CLONE1 isolation-check\$")" \
    "the isolation check runs exactly once, as real guest-side probes"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^exec -i $CLONE1 /bin/bash -c")" \
    "the runner is still started in the guest afterward"
assert_eq "fake-jit-config-AAAA" "$(cat "$T_STDIN_LOG")" \
    "the jit config still reaches the guest on stdin"
assert_eq "1" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "the mint still runs exactly once"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "a normal run still issues no DELETE call"

# --- (e) several listening ports: every port is probed against every
# target, and the LAN, router and tailnet fields arrive intact ---
# Regression test for the stdin-framing bug: _check_host_isolation used to
# send the (possibly multi-line) port list as the first of five
# newline-separated fields, and the guest's own `read -r ports` can only
# ever consume a single line — with more than one listening port, "ports"
# got only the first one and every field after it (lan, router, v4, v6)
# silently shifted by one line, so the check probed the wrong targets.
echo "-- (e) several listening ports: every port is probed against every target, and the LAN/router/tailnet fields arrive intact --"
T_LOG="$SCRATCH/t-isol-e.log"
OUT_LOG="$SCRATCH/out-isol-e.log"
HANDOVER_LOG="$SCRATCH/handover-isol-e.log"
CURL_TARGET_LOG="$SCRATCH/curl-targets-isol-e.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"; : > "$CURL_TARGET_LOG"
CURL_MINT_FAIL=0
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-e"
LSOF_BIN="$STUBBIN/lsof-isolation-multi"
GUEST_CURL_TARGET_LOG="$CURL_TARGET_LOG"
export GUEST_CURL_TARGET_LOG

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-linklocal" "$STUBBIN/guest-curl-logging"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then local cfg=""; read -r cfg; fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"
GUEST_CURL_TARGET_LOG=""

assert_rc 0 "$rc" "with several listening ports and isolation holding, the run still exits 0"

targets=$(cat "$CURL_TARGET_LOG")
assert_eq "13" "$(wc -l < "$CURL_TARGET_LOG" | tr -d ' ')" \
    "exactly 13 probes run: 3 ports x (gateway, LAN, tailnet v4, tailnet v6) plus the router"
for p in 22 4321 8080; do
    assert_eq "1" "$(printf '%s\n' "$targets" | grep -cFx -- "http://203.0.113.1:$p/")" \
        "port $p is probed against the clone's own gateway"
    assert_eq "1" "$(printf '%s\n' "$targets" | grep -cFx -- "http://192.0.2.1:$p/")" \
        "port $p is probed against the host's LAN address, intact"
    assert_eq "1" "$(printf '%s\n' "$targets" | grep -cFx -- "http://192.0.2.2:$p/")" \
        "port $p is probed against the host's tailnet v4 address, intact"
    assert_eq "1" "$(printf '%s\n' "$targets" | grep -cFx -- "http://[2001:db8::2]:$p/")" \
        "port $p is probed against the host's tailnet v6 address, intact"
done
assert_eq "1" "$(printf '%s\n' "$targets" | grep -cFx -- "http://192.0.2.254:80/")" \
    "the host's router is probed on port 80, intact"

# --- (f) the host has no listening TCP port at all: _check_host_isolation's
# own existing zero-ports refusal, exercised end to end for the first time —
# the guest is never even reached, since there is nothing to build a probe
# target list from. ---
echo "-- the host reports no listening TCP port at all, and the run refuses before the guest is ever reached --"
T_LOG="$SCRATCH/t-isol-f.log"
OUT_LOG="$SCRATCH/out-isol-f.log"
HANDOVER_LOG="$SCRATCH/handover-isol-f.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$HANDOVER_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-isol-f"
LSOF_BIN="$STUBBIN/lsof-isolation-empty"

t() {
    printf '%s\n' "$*" >> "$T_LOG"
    case "$1" in
        exec)
            if [ "$2" = "-i" ]; then local cfg=""; read -r cfg; fi
            return 0
            ;;
        list) printf '\n'; return 0 ;;
        *) return 0 ;;
    esac
}

SLEEP_BIN_SAVED="$SLEEP_BIN"
SLEEP_BIN="$STUBBIN/sleep-real-short"
start_boot_reader "$(_boot_fifo_path 1)" "$HANDOVER_LOG" >/dev/null

( main 1 >"$OUT_LOG" 2>&1 ); rc=$?
SLEEP_BIN="$SLEEP_BIN_SAVED"

assert_rc 1 "$rc" "no listening TCP port at all makes the run exit non-zero"
out=$(cat "$OUT_LOG")
assert_contains "$out" "failed: could not read the host's listening TCP ports (lsof returned nothing)" \
    "the refusal names lsof's own empty report as the cause"
t_log=$(cat "$T_LOG")
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^exec -i ')" \
    "the guest is never exec'd at all — there is nothing to probe with, so the check refuses before reaching it"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "no listening port reaches the mint — no runner is minted"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" \
    "nothing is deleted on GitHub — no runner was ever registered"
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- "^delete $CLONE1\$")" \
    "the clone, already booted by this point, is still deleted"

# === _load_host_isolation_config refuses a bad config file, and loads a
# good one (CQ-729) =========================================================
echo "== _load_host_isolation_config refuses a missing, wrongly-owned, group/other-writable, or incomplete config file =="

# -- missing file --
HOST_ISOLATION_CONF="$SCRATCH/no-such-host-isolation.conf"
out=$(_load_host_isolation_config 1 2>&1)
rc=$?
assert_rc 1 "$rc" "a missing config file refuses"
assert_contains "$out" "refused: missing: $HOST_ISOLATION_CONF" \
    "the refusal names the missing path"

# STAT_BIN is stubbed for this block only, the same way the earlier
# _ensure_boot_fifo permission block stubs it: these tests run as a
# non-root developer, so a file they create is never really root-owned.
cat > "$STUBBIN/stat-isoconf" <<'EOF'
#!/bin/bash
case "$2" in
    %Su) printf '%s\n' "${ISOCONF_STAT_OWNER:-root}" ;;
    %Lp) printf '%s\n' "${ISOCONF_STAT_MODE:-600}" ;;
esac
EOF
chmod +x "$STUBBIN/stat-isoconf"
export ISOCONF_STAT_OWNER ISOCONF_STAT_MODE
STAT_BIN_SAVED="$STAT_BIN"
STAT_BIN="$STUBBIN/stat-isoconf"

HOST_ISOLATION_CONF="$SCRATCH/wrong-owner-host-isolation.conf"
cat > "$HOST_ISOLATION_CONF" <<'EOF'
HOST_LAN_ADDR=192.0.2.1
HOST_ROUTER_ADDR=192.0.2.254
HOST_TAILNET_ADDR_V4=192.0.2.2
HOST_TAILNET_ADDR_V6=2001:db8::2
EOF

# -- not owned by root --
ISOCONF_STAT_OWNER=developer
ISOCONF_STAT_MODE=600
out=$(_load_host_isolation_config 1 2>&1)
rc=$?
ISOCONF_STAT_OWNER=root
assert_rc 1 "$rc" "a config file not owned by root refuses"
assert_contains "$out" "refused: owner is developer, not root" \
    "the refusal names the real owner"

# -- group-writable --
ISOCONF_STAT_MODE=660
out=$(_load_host_isolation_config 1 2>&1)
rc=$?
assert_rc 1 "$rc" "a group-writable config file refuses"
assert_contains "$out" "refused: group- or other-writable (mode 660)" \
    "the refusal names the real mode"

# -- other-writable --
ISOCONF_STAT_MODE=606
out=$(_load_host_isolation_config 1 2>&1)
rc=$?
ISOCONF_STAT_MODE=600
assert_rc 1 "$rc" "an other-writable config file refuses"
assert_contains "$out" "refused: group- or other-writable (mode 606)" \
    "the refusal names the real mode"

# -- missing key --
HOST_ISOLATION_CONF="$SCRATCH/missing-key-host-isolation.conf"
cat > "$HOST_ISOLATION_CONF" <<'EOF'
HOST_LAN_ADDR=192.0.2.1
HOST_ROUTER_ADDR=192.0.2.254
HOST_TAILNET_ADDR_V4=192.0.2.2
EOF
out=$(_load_host_isolation_config 1 2>&1)
rc=$?
assert_rc 1 "$rc" "a config file missing a key refuses"
assert_contains "$out" "refused: missing key(s): HOST_TAILNET_ADDR_V6" \
    "the refusal names the missing key"

STAT_BIN="$STAT_BIN_SAVED"

# -- a well-formed, root-owned, non-writable file loads all four values --
HOST_LAN_ADDR=""
HOST_ROUTER_ADDR=""
HOST_TAILNET_ADDR_V4=""
HOST_TAILNET_ADDR_V6=""
HOST_ISOLATION_CONF="$SCRATCH/good-host-isolation.conf"
cat > "$HOST_ISOLATION_CONF" <<'EOF'
HOST_LAN_ADDR=192.0.2.9
HOST_ROUTER_ADDR=192.0.2.253
HOST_TAILNET_ADDR_V4=192.0.2.8
HOST_TAILNET_ADDR_V6=2001:db8::9
EOF
_load_host_isolation_config 1 >/dev/null 2>&1
rc=$?
assert_rc 0 "$rc" "a well-formed, root-owned, non-writable config file loads"
assert_eq "192.0.2.9" "$HOST_LAN_ADDR" "HOST_LAN_ADDR is read from the config file"
assert_eq "192.0.2.253" "$HOST_ROUTER_ADDR" "HOST_ROUTER_ADDR is read from the config file"
assert_eq "192.0.2.8" "$HOST_TAILNET_ADDR_V4" "HOST_TAILNET_ADDR_V4 is read from the config file"
assert_eq "2001:db8::9" "$HOST_TAILNET_ADDR_V6" "HOST_TAILNET_ADDR_V6 is read from the config file"

# === A config value holding shell metacharacters is never executed (CQ-729)
# =============================================================================
# _load_host_isolation_config's own comment claims a value carrying shell
# metacharacters cannot reach a command line, because the file is parsed by
# hand — never sourced or eval'd. Each scenario below embeds a planted
# command in HOST_LAN_ADDR that would create a marker file if it ever ran,
# and proves it never does: not while the file is parsed, and not once the
# value reaches the guest stub over _check_host_isolation's own stdin pipe,
# where it must arrive as the literal string, not something eval'd a second
# time.
echo "== a config value holding shell metacharacters is parsed as a literal string and never executed =="

# -- a semicolon-joined command --
MARKER_SEMI="$SCRATCH/metachar-marker-semicolon"
rm -f "$MARKER_SEMI"
VALUE_SEMI="192.0.2.1;touch $MARKER_SEMI"
HOST_LAN_ADDR=""
HOST_ROUTER_ADDR=""
HOST_TAILNET_ADDR_V4=""
HOST_TAILNET_ADDR_V6=""
HOST_ISOLATION_CONF="$SCRATCH/metachar-semicolon-host-isolation.conf"
cat > "$HOST_ISOLATION_CONF" <<EOF
HOST_LAN_ADDR=$VALUE_SEMI
HOST_ROUTER_ADDR=192.0.2.254
HOST_TAILNET_ADDR_V4=192.0.2.2
HOST_TAILNET_ADDR_V6=2001:db8::2
EOF
_load_host_isolation_config 1 >/dev/null 2>&1
rc=$?
assert_rc 0 "$rc" \
    "a semicolon-joined command in HOST_LAN_ADDR is accepted — the loader validates only that a value is present, never its shape"
assert_eq "$VALUE_SEMI" "$HOST_LAN_ADDR" \
    "the value reaches HOST_LAN_ADDR exactly as written, semicolon included — parameter expansion, never eval or source"
assert_eq "0" "$([ -e "$MARKER_SEMI" ] && echo 1 || echo 0)" \
    "parsing the config file never runs the planted command"

# -- a command substitution --
MARKER_CMDSUB="$SCRATCH/metachar-marker-cmdsub"
rm -f "$MARKER_CMDSUB"
VALUE_CMDSUB="192.0.2.1\$(touch $MARKER_CMDSUB)"
HOST_LAN_ADDR=""
HOST_ROUTER_ADDR=""
HOST_TAILNET_ADDR_V4=""
HOST_TAILNET_ADDR_V6=""
HOST_ISOLATION_CONF="$SCRATCH/metachar-cmdsub-host-isolation.conf"
cat > "$HOST_ISOLATION_CONF" <<EOF
HOST_LAN_ADDR=$VALUE_CMDSUB
HOST_ROUTER_ADDR=192.0.2.254
HOST_TAILNET_ADDR_V4=192.0.2.2
HOST_TAILNET_ADDR_V6=2001:db8::2
EOF
_load_host_isolation_config 1 >/dev/null 2>&1
rc=$?
assert_rc 0 "$rc" \
    "a \$(...) command substitution in HOST_LAN_ADDR is accepted — the loader validates only that a value is present, never its shape"
assert_eq "$VALUE_CMDSUB" "$HOST_LAN_ADDR" \
    "the value reaches HOST_LAN_ADDR exactly as written, \$(...) included — never re-evaluated"
assert_eq "0" "$([ -e "$MARKER_CMDSUB" ] && echo 1 || echo 0)" \
    "parsing the config file never runs the planted command"

# -- both values, read back over _check_host_isolation's own stdin pipe to
# the guest, arrive as the literal string there too, and still never run the
# planted command. `t` here stands in for the guest clone: it reads the same
# five lines _check_host_isolation always sends and records the LAN line
# exactly as received, without executing anything — proving the value
# crosses that pipe as data, the same way the real guest's `read -r lan`
# would receive it. --
LSOF_BIN="$STUBBIN/lsof-isolation"
STDIN_LAN_CAPTURE="$SCRATCH/metachar-stdin-lan.log"

HOST_LAN_ADDR="$VALUE_SEMI"
HOST_ROUTER_ADDR="192.0.2.254"
HOST_TAILNET_ADDR_V4="192.0.2.2"
HOST_TAILNET_ADDR_V6="2001:db8::2"
: > "$STDIN_LAN_CAPTURE"
t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        local _isol_ports="" _isol_lan="" _isol_router="" _isol_v4="" _isol_v6=""
        read -r _isol_ports
        read -r _isol_lan
        read -r _isol_router
        read -r _isol_v4
        read -r _isol_v6
        printf '%s' "$_isol_lan" > "$STDIN_LAN_CAPTURE"
        return 1
    fi
    return 1
}
_check_host_isolation 1 "$CLONE1" >/dev/null 2>&1
assert_eq "$VALUE_SEMI" "$(cat "$STDIN_LAN_CAPTURE")" \
    "the semicolon-joined value reaches the guest's own stdin exactly as written — the same literal string, never re-evaluated in transit"
assert_eq "0" "$([ -e "$MARKER_SEMI" ] && echo 1 || echo 0)" \
    "the planted command is still never run once the value has crossed into the guest stub"

HOST_LAN_ADDR="$VALUE_CMDSUB"
: > "$STDIN_LAN_CAPTURE"
_check_host_isolation 1 "$CLONE1" >/dev/null 2>&1
assert_eq "$VALUE_CMDSUB" "$(cat "$STDIN_LAN_CAPTURE")" \
    "the \$(...) value reaches the guest's own stdin exactly as written too"
assert_eq "0" "$([ -e "$MARKER_CMDSUB" ] && echo 1 || echo 0)" \
    "the planted command is still never run"

# === --check-clone (CQ-729 round 2) =========================================
# The job path's own fresh-clone boot always carries
# --net-softnet-block=@host,224.0.0.0/4 (convivy-ci-boot-agent, hard-coded),
# so a listener planted on the host is unreachable from any clone the job
# path itself boots, and the work item's own test — plant a reachable port
# and watch the loop refuse; boot a clone with the block off and watch it
# refuse — can never be driven through a real job. --check-clone runs the
# same gate (_load_host_isolation_config then _check_host_isolation, both
# unchanged) against a clone an operator already booted by hand, with
# nothing else around it: no boot fifo, no mint, no VM lifecycle call, no
# refusal pause. A known-good config, restored here, since the metachar
# scenarios just above left $HOST_ISOLATION_CONF pointed at their own
# scratch files.
echo "== --check-clone (CQ-729 round 2) =="
HOST_ISOLATION_CONF="$SCRATCH/host-isolation.conf"
LSOF_BIN="$STUBBIN/lsof-isolation"

# -- (a) an isolated stub guest: exit 0, and none of the VM-lifecycle or
# mint/refusal-pause side effects a job path takes --
echo "-- (a) isolation holds: exit 0, no mint, no clone/stop/delete, no refusal pause --"
T_LOG="$SCRATCH/t-checkclone-ok.log"
SLEEP_LOG="$SCRATCH/sleep-checkclone-ok.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$T_LOG"; : > "$SLEEP_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-checkclone-ok"

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-linklocal"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    return 0
}

out=$(main --check-clone iso-check-ok 2>&1)
rc=$?
assert_rc 0 "$rc" "--check-clone exits 0 when isolation holds"
assert_contains "$out" "step=isolation-probe" "the probe step is logged"
assert_contains "$out" "outcome=ok" "the probe logs outcome=ok, the same as a job's own passing check"
t_log=$(cat "$T_LOG")
assert_eq "1" "$(printf '%s\n' "$t_log" | grep -c -- '^exec -i iso-check-ok isolation-check$')" \
    "the probe runs exactly once, against the named clone"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^clone ')" "check-clone never clones anything"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^stop ')" "check-clone never stops anything"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^delete ')" "check-clone never deletes anything"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" "check-clone never mints a runner"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" "with nothing ever minted, there is nothing on GitHub to delete"
assert_eq "0" "$(wc -l < "$SLEEP_LOG" | tr -d ' ')" "check-clone never sleeps — no boot wait, no refusal pause"
assert_eq "0" "$([ -e "$BOOT_FIFO_DIR" ] && echo 1 || echo 0)" "the boot handover fifo directory is never created"

# -- (b) a stub guest whose probe connects: exit 1, the same absences --
echo "-- (b) a probe connects: exit 1, same absences --"
T_LOG="$SCRATCH/t-checkclone-fail.log"
OUT_LOG="$SCRATCH/out-checkclone-fail.log"
SLEEP_LOG="$SCRATCH/sleep-checkclone-fail.log"
: > "$CURL_ARGV_LOG"; : > "$CURL_STDIN_LOG"; : > "$T_LOG"; : > "$SLEEP_LOG"
BOOT_FIFO_DIR="$SCRATCH/boot-fifo-checkclone-fail"
GUEST_CURL_REACHABLE="203.0.113.1:4321"
export GUEST_CURL_REACHABLE

t() {
    if [ "$1" = "exec" ] && [ "$2" = "-i" ] && [ "$4" = "/bin/bash" ] && [ "$5" = "-c" ]; then
        case "$6" in
            *"read -r ports"*)
                printf 'exec -i %s isolation-check\n' "$3" >> "$T_LOG"
                _isolation_guest_run "$6" "$STUBBIN/guest-route-ok" "$STUBBIN/guest-ifconfig-linklocal"
                return $?
                ;;
        esac
    fi
    printf '%s\n' "$*" >> "$T_LOG"
    return 0
}

( main --check-clone iso-check-fail >"$OUT_LOG" 2>&1 ); rc=$?
GUEST_CURL_REACHABLE=""
assert_rc 1 "$rc" "--check-clone exits 1 when a probe connects"
out=$(cat "$OUT_LOG")
assert_contains "$out" "step=isolation-probe" "the failing probe step is logged"
assert_contains "$out" "FAIL target=203.0.113.1:4321" "the failing row names its target and port"
t_log=$(cat "$T_LOG")
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^clone ')" "a failing check-clone still never clones anything"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^stop ')" "a failing check-clone still never stops anything"
assert_eq "0" "$(printf '%s\n' "$t_log" | grep -c -- '^delete ')" "a failing check-clone still never deletes anything"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" "a failing check-clone never reaches the mint"
assert_eq "0" "$(grep -c -- '-X DELETE' "$CURL_ARGV_LOG")" "nothing was ever registered, so nothing is ever deleted"
assert_eq "0" "$(wc -l < "$SLEEP_LOG" | tr -d ' ')" "a failing check-clone still never takes the job path's refusal pause"
assert_eq "0" "$([ -e "$BOOT_FIFO_DIR" ] && echo 1 || echo 0)" "the boot handover fifo directory is still never created"

# -- (c) a malformed clone name refuses before anything runs --
echo "-- (c) a malformed clone name refuses before t is ever called --"
T_LOG="$SCRATCH/t-checkclone-badname.log"
OUT_LOG="$SCRATCH/out-checkclone-badname.log"
: > "$T_LOG"
t() { printf '%s\n' "$*" >> "$T_LOG"; return 0; }

( main --check-clone '-rf' >"$OUT_LOG" 2>&1 ); rc=$?
assert_rc 1 "$rc" "a clone name starting with a hyphen refuses"
assert_contains "$(cat "$OUT_LOG")" "refused: bad clone name" \
    "the refusal names itself for a leading-hyphen clone name"

: > "$OUT_LOG"
( main --check-clone 'ci one' >"$OUT_LOG" 2>&1 ); rc=$?
assert_rc 1 "$rc" "a clone name holding a space refuses"

: > "$OUT_LOG"
( main --check-clone '' >"$OUT_LOG" 2>&1 ); rc=$?
assert_rc 1 "$rc" "an empty clone name refuses"

: > "$OUT_LOG"
( main --check-clone 'ci;rm -rf /' >"$OUT_LOG" 2>&1 ); rc=$?
assert_rc 1 "$rc" "a clone name holding a shell metacharacter refuses"

assert_eq "0" "$(wc -l < "$T_LOG" | tr -d ' ')" \
    "t is never called at all across every bad-name case above"
assert_eq "0" "$(grep -c -- 'generate-jitconfig' "$CURL_ARGV_LOG")" \
    "a bad clone name never reaches the mint either"

# -- (d) a missing host-isolation config file refuses, before the guest is
# ever reached --
echo "-- (d) a missing host-isolation config file refuses before probing anything --"
T_LOG="$SCRATCH/t-checkclone-noconf.log"
OUT_LOG="$SCRATCH/out-checkclone-noconf.log"
: > "$T_LOG"
HOST_ISOLATION_CONF_SAVED="$HOST_ISOLATION_CONF"
HOST_ISOLATION_CONF="$SCRATCH/no-such-host-isolation-checkclone.conf"
t() { printf '%s\n' "$*" >> "$T_LOG"; return 0; }

( main --check-clone iso-check-noconf >"$OUT_LOG" 2>&1 ); rc=$?
HOST_ISOLATION_CONF="$HOST_ISOLATION_CONF_SAVED"
assert_rc 1 "$rc" "a missing host-isolation config file refuses"
assert_contains "$(cat "$OUT_LOG")" "refused: missing: $SCRATCH/no-such-host-isolation-checkclone.conf" \
    "the refusal names the missing config path, the same as a job's own startup refusal"
assert_eq "0" "$(wc -l < "$T_LOG" | tr -d ' ')" \
    "the guest is never reached when the config is missing"

rm -rf "$SCRATCH"
finish
