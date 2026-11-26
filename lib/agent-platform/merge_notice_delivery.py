"""merge_notice_delivery — slice S3 of the merge-notice plan
(platform/specs/merge-notice-plan).

S2 (`merge_notice.py`) queues one durable notice per merged pull request in
`<crew>.jsonl`, for the crew that opened it. Nothing delivers them. This is
the pass that does: for every crew the registry names, read its queued
notices (`merge_notice.queued_notices`) and paste each one into that crew's
live tmux session, through `session_input.deliver_notice` — never
`session_input.send_message`, whose unconditional clear-then-Enter is
exactly what a notice must never risk doing to whatever the crew's own
operator is mid-typing. See that function's docstring for why.

A crew is skipped, its notices left queued, when any of these holds:
  * no tmux session is live for it;
  * `session_state.session_state` reads its state as `blocked` (a picker is
    up; a paste there answers the picker rather than arriving as a message);
  * a rollover is under way — SEE `_rollover_in_progress`;
  * its input line is not empty, read through the same `_read_input_box`
    `send_message` uses to verify a paste landed.

A delivery that lands cleanly is confirmed against the crew's own
transcript (`session_input.await_delivery`) before `merge_notice.
mark_delivered` runs — "delivered" means the transcript shows it, not
merely that `deliver_notice` returned without raising. A delivery that
finds something else already in the input line comes back `"collided"`
from `deliver_notice`, with no `Enter` sent; this marks it
`merge_notice.mark_collided` and does not retry it this pass. A delivery
whose paste and Enter went out but whose confirmation `await_delivery`
never finds is marked `merge_notice.mark_unconfirmed` and is just as
terminal: the notice was already sent once, so resending it on the next
pass would say it twice rather than fix anything.

NOTHING FROM THE PULL REQUEST ITSELF reaches a delivered notice, because
nothing but validated fields ever reached the queued one — see
`merge_notice`'s own module docstring. `notice_text` builds the line from
exactly the fields S2 stored: `repo`, `pr`, `sha`, `merged_at`, the optional
linked `item`, and `crew_source` (to decide the fallback suffix) — never the
pull request's own title, body, branch or author, none of which S2 ever
wrote to the outbox in the first place.

NO SEPARATE OPT-OUT CHECK HERE. `merge_notice.enqueue_merge_notice` already
refuses to queue a notice for a crew whose registry entry carries
`merge_notices: false` (`"skipped:opted_out"`), so a notice reaching an
outbox file has already passed that gate once. A crew flipping the flag
between its notice being queued and this pass running would need a second
check to catch — and nothing has been observed to do that; adding a guard
for it would be exactly the unwarranted-guard shape this platform's own
convention refuses. If that changes, the fix belongs here, keyed on a real
occurrence.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import co_rollover as CR
import co_style_render as CSR
import merge_notice as MN
import projects
import session_input as SI
import session_state as SS
import tmux_transcript as TT

LogFn = Callable[[str], None]


def _default_log(message: str) -> None:
    print(message, file=sys.stderr)


# The reasons `deliver_queued_for_crew` leaves a crew's queue untouched.
SKIP_NO_SESSION = "no session is live"
SKIP_BLOCKED = "the session is waiting on a question"
SKIP_ROLLOVER = "a rollover is under way"
SKIP_INPUT_NOT_EMPTY = "the input line is not empty"

# How late a delivery can land after its own `merged_at` before this logs an
# age statement for it — the module docstring's own STORAGE note: "one
# delivered more than an hour after `merged_at` states its age."
_LATE_DELIVERY_AFTER = timedelta(hours=1)


def notice_text(notice: dict[str, Any]) -> str:
    """The exact line a queued notice becomes in a crew's input box, built
    only from the fields S2 validated and stored — never the pull request's
    own title, body, branch or author."""
    text = (f"[keel merged] {notice['repo']}#{notice['pr']} merged "
            f"{notice['merged_at']}, merge commit {notice['sha']}")
    item = notice.get("item")
    if item:
        text += f"; work item {item}"
    if notice.get("crew_source") == "repo_owner":
        text += " (sent to the repo's owning crew)"
    return text


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_statement(notice: dict[str, Any], delivered_at: str) -> str | None:
    """A line stating how late *notice* was delivered, when delivered more
    than `_LATE_DELIVERY_AFTER` after its own `merged_at` — `None` when the
    delay cannot be computed (a malformed timestamp, never raised here) or
    does not exceed that bound."""
    try:
        merged = datetime.fromisoformat(notice["merged_at"])
        delivered = datetime.fromisoformat(delivered_at)
    except (KeyError, TypeError, ValueError):
        return None
    delay = delivered - merged
    if delay <= _LATE_DELIVERY_AFTER:
        return None
    minutes = int(delay.total_seconds() // 60)
    return (f"{notice['repo']}#{notice['pr']} delivered {minutes} minute(s) after "
            f"it merged ({notice['merged_at']} -> {delivered_at})")


def _registered_crews() -> dict[str, tuple[str, dict[str, Any]]]:
    """Every crew name the registry names, mapped to `(slug, unit)` — the
    lowest slug wins for a crew several project slugs share (ARCH-426),
    mirroring `merge_notice._crew_registry_entry`'s own tie-break."""
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for slug, unit in sorted(projects.load().items()):
        crew = unit.get("crew")
        if isinstance(crew, str) and crew and crew not in out:
            out[crew] = (slug, unit)
    return out


def _session_name(slug: str, unit: dict[str, Any]) -> str:
    """The crew's own LIVE tmux session name — `co_style_render.
    deck_key_for`, the same lookup Deck's own `railNames` map uses: the
    unit's `tmux_session` field when it sets one (a crew running more than
    one tmux session), else its `crew` field."""
    return CSR.deck_key_for(slug, unit)


def _handoff_dirs_for_product(product: str) -> list[Path]:
    """Every `co-<product>-*` handoff directory within
    `tmux_transcript`'s own recent-day search window, across the shared
    runs root and every registered private crew's own — `TT._recent_run_dirs`,
    reused rather than re-walking `RUNS_ROOT` here."""
    dirs: list[Path] = []
    for day_dir in TT._recent_run_dirs():
        try:
            children = sorted(day_dir.glob(f"co-{product}-*"))
        except OSError:
            continue
        dirs.extend(c for c in children if c.is_dir())
    return dirs


def _newest_rollover_side_channel(product: str) -> dict[str, Any] | None:
    """The side channel (`co_rollover.SIDE_CHANNEL_NAME`) of the NEWEST (by
    its own mtime) handoff directory minted for *product* — `None` when no
    handoff directory for it carries one."""
    newest_dir: Path | None = None
    newest_mtime = -1.0
    for d in _handoff_dirs_for_product(product):
        side = d / CR.SIDE_CHANNEL_NAME
        try:
            mtime = side.stat().st_mtime
        except OSError:
            continue
        if mtime > newest_mtime:
            newest_mtime = mtime
            newest_dir = d
    if newest_dir is None:
        return None
    return CR.read_side_channel(newest_dir / "handoff.md")


def _rollover_in_progress(product: str, session_name: str) -> bool:
    """Whether a rollover is under way for *session_name* — either its tmux
    session carries more than one pane running a claude process (the window
    between the successor's pickup and the predecessor's pane being killed,
    `co_rollover.close_out`), or the newest handoff directory minted for
    *product* has a side channel still reading `picked_up: false`.

    Pane counting goes through `tmux_transcript.panes`/`claude_pids_for_pane`
    — a walk of each pane's own process tree — never `pane_current_command`,
    which reports Claude Code's version string rather than anything that
    tells one pane's occupant apart from another's.
    """
    claude_panes = sum(
        1 for _, pane_pid in TT.panes(session_name)
        if TT.claude_pids_for_pane(pane_pid))
    if claude_panes > 1:
        return True
    side = _newest_rollover_side_channel(product)
    return bool(side is not None and side.get("picked_up") is False)


def deliver_queued_for_crew(crew: str, slug: str, unit: dict[str, Any], *,
                           log: LogFn = _default_log) -> dict[str, Any]:
    """Deliver every currently queued notice for *crew*, one at a time,
    stopping the moment a notice cannot be delivered. Returns
    `{"delivered": [...], "collided": [...], "unconfirmed": [...],
    "skipped": reason | None}`.

    EVERY CHECK IS RE-READ BEFORE EACH NOTICE, not only once for the whole
    crew: delivering one notice changes what the crew's session is doing
    (its input line, briefly its transcript), so the preconditions for the
    NEXT notice in the same pass are re-established fresh rather than
    assumed to still hold from before the first paste.
    """
    result: dict[str, Any] = {
        "delivered": [], "collided": [], "unconfirmed": [], "skipped": None}
    try:
        notices = MN.queued_notices(crew)
    except ValueError as exc:
        log(f"merge-notice-deliver: {crew}: {exc}")
        result["skipped"] = "invalid crew name"
        return result
    if not notices:
        return result

    session_name = _session_name(slug, unit)
    home_dir = unit.get("home_dir")
    product = Path(home_dir).name if isinstance(home_dir, str) and home_dir else None

    while notices:
        try:
            pane_id, claude_pid = SI.resolve_pane(session_name)
        except TT.JoinError:
            result["skipped"] = SKIP_NO_SESSION
            break

        state = SS.session_state(session_name, brief=True).get("state")
        if state == "blocked":
            result["skipped"] = SKIP_BLOCKED
            break

        if product and _rollover_in_progress(product, session_name):
            result["skipped"] = SKIP_ROLLOVER
            break

        line = SI._read_input_box(pane_id, claude_pid)
        if line is None or line != "":
            result["skipped"] = SKIP_INPUT_NOT_EMPTY
            break

        notice = notices[0]
        text = notice_text(notice)
        transcript, since = SI.transcript_offset(session_name, pane=(pane_id, claude_pid))
        outcome = SI.deliver_notice(session_name, pane_id, text, claude_pid=claude_pid)
        when = _now_iso()

        if outcome == "collided":
            MN.mark_collided(crew, notice["repo"], notice["pr"], when)
            log(f"merge-notice-deliver: {crew}: collided delivering "
                f"{notice['repo']}#{notice['pr']} — the input line held something "
                "else when the paste landed; left queued, not retried")
            result["collided"].append(notice)
            break

        try:
            SI.await_delivery(session_name, text, transcript, since)
        except SI.InputError as exc:
            MN.mark_unconfirmed(crew, notice["repo"], notice["pr"], when)
            log(f"merge-notice-deliver: {crew}: sent but could not confirm delivery of "
                f"{notice['repo']}#{notice['pr']} against the transcript ({exc}); "
                "marked unconfirmed, will not be resent")
            result["unconfirmed"].append(notice)
            break

        MN.mark_delivered(crew, notice["repo"], notice["pr"], when)
        result["delivered"].append(notice)
        age = _age_statement(notice, when)
        if age is not None:
            log(f"merge-notice-deliver: {crew}: {age}")

        notices = MN.queued_notices(crew)

    return result


def run_once(*, log: LogFn = _default_log) -> dict[str, dict[str, Any]]:
    """One pass over every crew the registry names. Returns `{crew: result}`
    for every crew that had something to report (a delivery, a collision, an
    unconfirmed send, or a skip) — a crew with an empty or absent outbox is
    left out entirely.

    One crew's failure — an exception `deliver_queued_for_crew` itself does
    not catch — is logged and skipped rather than stopping the pass; every
    OTHER crew's outbox is independent of it.
    """
    summary: dict[str, dict[str, Any]] = {}
    for crew, (slug, unit) in sorted(_registered_crews().items()):
        try:
            result = deliver_queued_for_crew(crew, slug, unit, log=log)
        except Exception as exc:  # noqa: BLE001 — one crew must not stop the pass
            log(f"merge-notice-deliver: {crew}: {exc}")
            continue
        if (result["delivered"] or result["collided"] or result["unconfirmed"]
                or result["skipped"]):
            summary[crew] = result
    return summary
