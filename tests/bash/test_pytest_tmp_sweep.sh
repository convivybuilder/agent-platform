#!/bin/bash
# tests/bash/test_pytest_tmp_sweep.sh — bin/pytest-tmp-sweep's removal rule
# (issue_01M7GSJ08WWKE7NRFQZN1AV65C): a pytest-<n> dir goes only when its
# .lock names a dead pid, it is more than two hours old, it is not among the
# three highest-numbered, and it is not pytest-current's target. Every run
# below points PYTEST_TMP_SWEEP_ROOT and HOME at scratch directories, so this
# never reads or writes this machine's real pytest-of-<user> trees or real
# ~/.local/state. Run under /bin/bash (3.2.57), per ARCH-082.

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
. "$HERE/lib.sh"

SWEEP="$REPO_ROOT/bin/pytest-tmp-sweep"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# A pid nothing owns: a trivial background job, waited on, so it is a real
# pid this test's own session held a moment ago and is guaranteed dead by
# the time any fixture below names it.
: & DEAD_PID=$!
wait "$DEAD_PID" 2>/dev/null
if kill -0 "$DEAD_PID" 2>/dev/null; then
    echo "  FAIL: fixture setup — pid $DEAD_PID is still alive after wait" >&2
    _FAIL=$((_FAIL + 1))
fi

OLD_STAMP="202001010000"          # touch -t: far more than two hours old
RECENT_STAMP=$(date '+%Y%m%d%H%M') # touch -t: now — well under two hours old

# make_dir <root> <n> <lock-pid-or-empty> <old|recent>
make_dir() {
    local root="$1" n="$2" lock_pid="$3" age="$4"
    mkdir -p "$root/pytest-$n"
    [ -n "$lock_pid" ] && printf '%s' "$lock_pid" > "$root/pytest-$n/.lock"
    case "$age" in
        old) touch -t "$OLD_STAMP" "$root/pytest-$n" ;;
        recent) touch -t "$RECENT_STAMP" "$root/pytest-$n" ;;
    esac
}

# build_fixture <tag> -> prints "<root> <fake-home>". Lays down all six
# shapes the sweep must tell apart: one that goes, and five that must stay
# for five different reasons.
build_fixture() {
    local tag="$1"
    local root="$WORK/$tag/pytest-of-synthuser"
    local home="$WORK/$tag/home"
    mkdir -p "$root" "$home"
    make_dir "$root" 1 "$DEAD_PID" old    # dead owner, >2h old            -> REMOVED
    make_dir "$root" 2 "$$" old           # live owner (this test), >2h   -> kept
    make_dir "$root" 3 "$DEAD_PID" recent # dead owner, <2h old           -> kept
    make_dir "$root" 4 "" old             # no .lock at all               -> kept
    make_dir "$root" 10 "$DEAD_PID" old
    make_dir "$root" 11 "$DEAD_PID" old
    make_dir "$root" 12 "$DEAD_PID" old   # the three highest-numbered    -> kept
    make_dir "$root" 5 "$DEAD_PID" old    # pytest-current's target       -> kept
    ln -s "$root/pytest-5" "$root/pytest-current"
    printf '%s %s\n' "$root" "$home"
}

# mutate_drop_line <dest> <exact line substring>: a copy of the real script
# with every line containing that substring removed. Never git checkout —
# this edits a scratch copy and the real bin/pytest-tmp-sweep is untouched.
mutate_drop_line() {
    awk -v pat="$2" 'index($0, pat) == 0' "$SWEEP" > "$1"
    chmod +x "$1"
}

# mutate_drop_block <dest> <start-line substring>: as above, but drops every
# line from the first one containing that substring through the next line
# that is bare "fi" (its matching close — nothing nested sits between them
# in the block this is used against).
mutate_drop_block() {
    awk -v s="$2" '
        BEGIN { skip = 0 }
        skip == 0 && index($0, s) > 0 { skip = 1; next }
        skip == 1 {
            t = $0
            gsub(/^[ \t]+|[ \t]+$/, "", t)
            if (t == "fi") { skip = 0 }
            next
        }
        { print }
    ' "$SWEEP" > "$1"
    chmod +x "$1"
}

# --- the real script: exactly the one directory that must go, goes ----------

fixture=$(build_fixture base)
ROOT=${fixture%% *}
FAKE_HOME=${fixture#* }
PYTEST_TMP_SWEEP_ROOT="$ROOT" HOME="$FAKE_HOME" "$SWEEP"

[ -d "$ROOT/pytest-1" ]; assert_eq "1" "$?" "dead owner, >2h old: removed"
[ -d "$ROOT/pytest-2" ]; assert_eq "0" "$?" "live owner (this test's own pid): kept"
[ -d "$ROOT/pytest-3" ]; assert_eq "0" "$?" "dead owner, <2h old: kept"
[ -d "$ROOT/pytest-4" ]; assert_eq "0" "$?" "no .lock: kept"
[ -d "$ROOT/pytest-10" ] && [ -d "$ROOT/pytest-11" ] && [ -d "$ROOT/pytest-12" ]
assert_eq "0" "$?" "the three highest-numbered: kept"
[ -d "$ROOT/pytest-5" ]; assert_eq "0" "$?" "pytest-current's target: kept"

LOGFILE="$FAKE_HOME/.local/state/pytest-tmp-sweep/sweep.log"
[ -f "$LOGFILE" ]; assert_eq "0" "$?" "the sweep wrote its own log"
log_content=$(cat "$LOGFILE" 2>/dev/null)
assert_contains "$log_content" "removed $ROOT/pytest-1 (" \
    "one line per removal names the directory and a size"
assert_contains "$log_content" "summary: " "one summary line per run"

# --- each keep case: proven against a mutated copy with its own guard gone --
#
# Each run below is the SAME fixture shape, on its own scratch root, swept by
# a copy of bin/pytest-tmp-sweep with exactly one guard deleted. That the
# targeted directory is removed under the mutation — and only because of the
# missing guard, since every other guard in the copy is untouched — is the
# proof the real script's guard is what keeps it.

MUT="$WORK/mutant"

# 1. the live-owner check: without it, pytest-2 (owned by this test's own
#    live pid) is swept away like a dead one.
mutate_drop_line "$MUT" 'kill -0 "$pid" 2>/dev/null && continue'
fixture=$(build_fixture live_owner)
ROOT=${fixture%% *}; FAKE_HOME=${fixture#* }
PYTEST_TMP_SWEEP_ROOT="$ROOT" HOME="$FAKE_HOME" "$MUT"
[ -d "$ROOT/pytest-2" ]; assert_eq "1" "$?" \
    "without the live-owner check, a live-owned dir is wrongly removed"

# 2. the two-hour-floor check: without it, pytest-3 (dead owner, minutes
#    old) is swept away like a three-day-old one.
mutate_drop_line "$MUT" '[ "$age" -gt "$MIN_AGE_SECONDS" ] || continue'
fixture=$(build_fixture young)
ROOT=${fixture%% *}; FAKE_HOME=${fixture#* }
PYTEST_TMP_SWEEP_ROOT="$ROOT" HOME="$FAKE_HOME" "$MUT"
[ -d "$ROOT/pytest-3" ]; assert_eq "1" "$?" \
    "without the two-hour floor, a fresh dir is wrongly removed"

# 3. the lock-exists check: without it, pytest-4 (no .lock — a normal exit
#    pytest's own cleanup owns) is swept away.
mutate_drop_line "$MUT" '[ -f "$lock" ] || continue'
fixture=$(build_fixture no_lock)
ROOT=${fixture%% *}; FAKE_HOME=${fixture#* }
PYTEST_TMP_SWEEP_ROOT="$ROOT" HOME="$FAKE_HOME" "$MUT"
[ -d "$ROOT/pytest-4" ]; assert_eq "1" "$?" \
    "without the lock-exists check, a lock-less dir is wrongly removed"

# 4. the keep-three check: without it, pytest-10/11/12 (the three
#    highest-numbered, otherwise dead+old) are swept away.
mutate_drop_line "$MUT" '[ "$is_kept" -eq 1 ] && continue'
fixture=$(build_fixture top_three)
ROOT=${fixture%% *}; FAKE_HOME=${fixture#* }
PYTEST_TMP_SWEEP_ROOT="$ROOT" HOME="$FAKE_HOME" "$MUT"
[ -d "$ROOT/pytest-10" ] || [ -d "$ROOT/pytest-11" ] || [ -d "$ROOT/pytest-12" ]
assert_eq "1" "$?" \
    "without the keep-three check, the newest three are wrongly removed"

# 5. the pytest-current check: without it, pytest-5 (the symlink's target,
#    otherwise dead+old+outside the newest three) is swept away.
mutate_drop_block "$MUT" 'if [ -n "$current_target" ]; then'
fixture=$(build_fixture current_target)
ROOT=${fixture%% *}; FAKE_HOME=${fixture#* }
PYTEST_TMP_SWEEP_ROOT="$ROOT" HOME="$FAKE_HOME" "$MUT"
[ -d "$ROOT/pytest-5" ]; assert_eq "1" "$?" \
    "without the pytest-current check, its target is wrongly removed"

finish
