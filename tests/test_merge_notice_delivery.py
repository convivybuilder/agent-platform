"""merge_notice_delivery — slice S3 of the merge-notice plan
(platform/specs/merge-notice-plan).

Every collaborator this module drives — `session_input`, `session_state`,
`tmux_transcript` — is stubbed; nothing here shells out to a real `tmux`.
The rollover-side-channel tests are the one exception that touches a real
filesystem (`co_rollover.write_side_channel`/`read_side_channel` against a
`tmp_path` `RUNS_ROOT`), because that discovery walk is this module's own
logic and worth exercising for real rather than mocking its own answer.
Every repo, crew and item id is synthetic.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import co_rollover as CR
import merge_notice as MN
import merge_notice_delivery as MND
import projects
import session_input as SI
import session_state as SS
import tmux_transcript as TT

CREW = "fleet-crew"
SLUG = "fleet"
REPO = "synthetic-org/fleet-repo"
PR = 42
SHA = "a" * 40
MERGED_AT = "2026-11-10T00:00:00Z"


@pytest.fixture(autouse=True)
def _registry(tmp_path, monkeypatch):
    """One synthetic crew, `fleet-crew`, owning project `fleet` whose
    `home_dir` basename (`fleet-repo`) is the product name its handoff
    directories are minted under (`co_rollover.mint_handoff_dir`'s own
    convention)."""
    registry = {
        SLUG: {
            "class": "project", "display": "Fleet", "owner": "test-owner",
            "home_dir": "<root>/fleet-repo", "dirs": [], "crew": CREW,
            "lifecycle": "active", "products": [], "kb": "local",
            "repos": ["fleet-repo"], "aliases": [],
            "github_owner": "synthetic-org",
        },
    }
    p = tmp_path / "synthetic-projects.json"
    p.write_text(json.dumps(registry))
    monkeypatch.setattr(projects, "PROJECTS_JSON", p)
    projects._load_raw.cache_clear()
    yield
    projects._load_raw.cache_clear()


@pytest.fixture
def unit():
    return projects.load()[SLUG]


@pytest.fixture(autouse=True)
def _outbox(tmp_path, monkeypatch):
    """Every test's outbox lives under its own `tmp_path`, never the
    operator's real `~/.local/state/convivy/merge-notices/`."""
    outbox = tmp_path / "merge-notices"
    monkeypatch.setattr(MN, "_outbox_dir", lambda: outbox)
    return outbox


@pytest.fixture(autouse=True)
def _live_session(monkeypatch):
    """The default collaborators: one live claude pane, an idle session, an
    empty input line, and a `deliver_notice` double that records what it
    was asked to send and reports it landed. Returns the list of
    `(session_name, pane_id, text)` tuples `deliver_notice` was called with
    — empty means the pass never got as far as pasting anything."""
    monkeypatch.setattr(SI, "resolve_pane", lambda name: ("%1", 4242))
    monkeypatch.setattr(SS, "session_state", lambda name, brief=False: {"state": "idle"})
    monkeypatch.setattr(TT, "panes", lambda name: [("%1", 111)])
    monkeypatch.setattr(TT, "claude_pids_for_pane", lambda pid: [222])
    monkeypatch.setattr(SI, "_read_input_box", lambda pane_id, claude_pid=None: "")
    monkeypatch.setattr(
        SI, "transcript_offset",
        lambda name, pane=None: (Path("/fake/transcript.jsonl"), 0))
    monkeypatch.setattr(
        SI, "await_delivery",
        lambda name, text, transcript, since, deadline=5.0: None)

    sent: list[tuple[str, str, str]] = []

    def fake_deliver(name, pane_id, text, settle=SI.PASTE_SETTLE_SECONDS, claude_pid=None):
        sent.append((name, pane_id, text))
        return "sent"

    monkeypatch.setattr(SI, "deliver_notice", fake_deliver)
    return sent


def _queue(outbox: Path, *, crew: str = CREW, repo: str = REPO, pr: int = PR,
          sha: str = SHA, merged_at: str = MERGED_AT, item=None,
          crew_source: str = "opener") -> None:
    """Appends a well-formed queued record directly, bypassing
    `enqueue_merge_notice` (S2's own concern, covered in
    `test_merge_notice.py`) — mirrors that file's own `_write_raw_line`."""
    outbox.mkdir(parents=True, exist_ok=True)
    path = outbox / f"{crew}.jsonl"
    record = {
        "repo": repo, "pr": pr, "sha": sha, "merged_at": merged_at, "item": item,
        "crew": crew, "crew_source": crew_source, "state": "queued",
        "queued_at": merged_at, "delivered_at": None,
    }
    with open(path, "a") as fh:
        fh.write(json.dumps(record) + "\n")


# --- notice_text: built only from what S2 validated and stored -------------


def test_notice_text_carries_no_item_or_fallback_by_default():
    text = MND.notice_text({"repo": REPO, "pr": PR, "sha": SHA, "merged_at": MERGED_AT,
                            "item": None, "crew_source": "opener"})
    assert text == f"[keel merged] {REPO}#{PR} merged {MERGED_AT}, merge commit {SHA}"


def test_notice_text_includes_the_linked_item():
    item = "issue_" + "A" * 26
    text = MND.notice_text({"repo": REPO, "pr": PR, "sha": SHA, "merged_at": MERGED_AT,
                            "item": item, "crew_source": "opener"})
    assert text.endswith(f"; work item {item}")


def test_notice_text_appends_the_fallback_suffix_for_the_repo_owner_crew():
    text = MND.notice_text({"repo": REPO, "pr": PR, "sha": SHA, "merged_at": MERGED_AT,
                            "item": None, "crew_source": "repo_owner"})
    assert text.endswith("(sent to the repo's owning crew)")


def test_notice_text_never_mentions_crew_source_itself():
    """The fallback suffix is a consequence of `crew_source`, never the
    field's own value leaking into the line."""
    text = MND.notice_text({"repo": REPO, "pr": PR, "sha": SHA, "merged_at": MERGED_AT,
                            "item": None, "crew_source": "repo_owner"})
    assert "repo_owner" not in text


# --- the age statement: logged, never pasted --------------------------------


def test_a_prompt_delivery_logs_no_age_statement(_outbox, unit, _live_session):
    recent = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _queue(_outbox, merged_at=recent)
    logs: list[str] = []
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit, log=logs.append)
    assert len(result["delivered"]) == 1
    assert logs == []


def test_a_late_delivery_logs_its_age(_outbox, unit, _live_session):
    late = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _queue(_outbox, merged_at=late)
    logs: list[str] = []
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit, log=logs.append)
    assert len(result["delivered"]) == 1
    assert any("minute" in m and "delivered" in m for m in logs)
    # Never pasted: the text sent to the pane is exactly the fixed-format
    # notice, never a statement about its own age.
    sent_text = _live_session[0][2]
    assert "minute" not in sent_text


# --- the ordinary path -------------------------------------------------------


def test_an_empty_line_receives_the_notice_and_marks_it_delivered(
        _outbox, unit, _live_session):
    _queue(_outbox)
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result["skipped"] is None
    assert result["collided"] == []
    assert len(result["delivered"]) == 1
    delivered = result["delivered"][0]
    assert _live_session == [(CREW, "%1", MND.notice_text(delivered))]
    assert MN.queued_notices(CREW) == []


def test_a_crew_with_no_outbox_does_nothing(unit, _live_session):
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result == {"delivered": [], "collided": [], "unconfirmed": [], "skipped": None}
    assert _live_session == []


def test_a_delivered_notice_is_never_sent_again(_outbox, unit, _live_session):
    _queue(_outbox)
    first = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert len(first["delivered"]) == 1
    second = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert second == {"delivered": [], "collided": [], "unconfirmed": [], "skipped": None}
    assert len(_live_session) == 1, "deliver_notice must not be called a second time"


# --- the four skip conditions, each leaving the notice queued untouched ----


def test_no_live_session_leaves_the_notice_queued(_outbox, unit, _live_session, monkeypatch):
    _queue(_outbox)

    def raise_join_error(name):
        raise TT.JoinError(f"no such tmux session: {name!r}")

    monkeypatch.setattr(SI, "resolve_pane", raise_join_error)
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result["skipped"] == MND.SKIP_NO_SESSION
    assert _live_session == []
    assert len(MN.queued_notices(CREW)) == 1


def test_a_blocked_session_leaves_the_notice_queued(_outbox, unit, _live_session, monkeypatch):
    _queue(_outbox)
    monkeypatch.setattr(SS, "session_state", lambda name, brief=False: {"state": "blocked"})
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result["skipped"] == MND.SKIP_BLOCKED
    assert _live_session == []
    assert len(MN.queued_notices(CREW)) == 1


def test_a_draft_in_the_line_leaves_it_queued_and_untouched(
        _outbox, unit, _live_session, monkeypatch):
    _queue(_outbox)
    monkeypatch.setattr(
        SI, "_read_input_box",
        lambda pane_id, claude_pid=None: "an operator's half-typed sentence")
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result["skipped"] == MND.SKIP_INPUT_NOT_EMPTY
    assert _live_session == [], "deliver_notice, and so any keystroke, must never be reached"
    assert len(MN.queued_notices(CREW)) == 1


def test_two_claude_panes_leaves_the_notice_queued(_outbox, unit, _live_session, monkeypatch):
    """The window between a successor's pickup and the predecessor's pane
    being killed: both are alive, counted by walking each pane's own
    process tree."""
    _queue(_outbox)
    monkeypatch.setattr(TT, "panes", lambda name: [("%1", 111), ("%2", 112)])
    monkeypatch.setattr(TT, "claude_pids_for_pane", lambda pid: [pid])
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result["skipped"] == MND.SKIP_ROLLOVER
    assert _live_session == []
    assert len(MN.queued_notices(CREW)) == 1


def test_a_pending_pickup_side_channel_leaves_the_notice_queued(
        _outbox, unit, _live_session, monkeypatch, tmp_path):
    """The other rollover signal: a real `co-rollover-state.json`, written
    by `co_rollover.write_side_channel` exactly as a live rollover would,
    still reading `picked_up: false`. Exercises the real directory walk
    (`_handoff_dirs_for_product`/`_newest_rollover_side_channel`), not a
    stub of its answer."""
    _queue(_outbox)
    runs_root = tmp_path / "agent-runs"
    today = date.today().isoformat()
    handoff_dir = runs_root / today / "co-fleet-repo-1200"
    handoff_dir.mkdir(parents=True)
    CR.write_side_channel(handoff_dir / "handoff.md", {"picked_up": False})
    monkeypatch.setattr(TT, "RUNS_ROOT", runs_root)

    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result["skipped"] == MND.SKIP_ROLLOVER
    assert _live_session == []
    assert len(MN.queued_notices(CREW)) == 1


def test_a_completed_pickup_side_channel_does_not_block_delivery(
        _outbox, unit, _live_session, monkeypatch, tmp_path):
    """The positive control for the test above: the same side channel, once
    `picked_up` has flipped true, must not hold a notice back."""
    _queue(_outbox)
    runs_root = tmp_path / "agent-runs"
    today = date.today().isoformat()
    handoff_dir = runs_root / today / "co-fleet-repo-1200"
    handoff_dir.mkdir(parents=True)
    CR.write_side_channel(handoff_dir / "handoff.md", {"picked_up": True})
    monkeypatch.setattr(TT, "RUNS_ROOT", runs_root)

    result = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert result["skipped"] is None
    assert len(result["delivered"]) == 1


# --- collision: marked, logged, never retried this pass --------------------


def test_a_collision_marks_the_notice_collided_and_stops_this_pass(
        _outbox, unit, _live_session, monkeypatch):
    _queue(_outbox, pr=PR)
    _queue(_outbox, pr=PR + 1)  # a second queued notice, never attempted

    monkeypatch.setattr(
        SI, "deliver_notice",
        lambda name, pane_id, text, settle=SI.PASTE_SETTLE_SECONDS, claude_pid=None: "collided")
    logs: list[str] = []
    result = MND.deliver_queued_for_crew(CREW, SLUG, unit, log=logs.append)

    assert result["skipped"] is None
    assert result["delivered"] == []
    assert len(result["collided"]) == 1
    assert result["collided"][0]["pr"] == PR
    assert any("collided" in m for m in logs)

    remaining = MN.queued_notices(CREW)
    assert [n["pr"] for n in remaining] == [PR + 1], \
        "the collided notice is marked; the untried one is left exactly as queued"


def _raw_record(outbox: Path, crew: str, pr: int) -> dict:
    path = outbox / f"{crew}.jsonl"
    for line in path.read_text().splitlines():
        if line.strip():
            rec = json.loads(line)
            if rec["pr"] == pr:
                return rec
    raise AssertionError(f"no outbox record for pr {pr}")


def test_an_unconfirmed_delivery_is_marked_and_never_resent(
        _outbox, unit, _live_session, monkeypatch):
    """`deliver_notice` reporting `"sent"` is not enough on its own —
    `mark_delivered` runs only once the transcript confirms it. An
    unconfirmed send is terminal: the paste and Enter already went out, so
    a second pass over the same outbox must send no keys and paste nothing
    (round 2 of #1194, reviewer and security-reviewer finding: the prior
    behaviour left the notice `queued`, and every 180s pass re-pasted and
    re-submitted it for as long as confirmation kept failing)."""
    _queue(_outbox)
    monkeypatch.setattr(
        SI, "await_delivery",
        lambda name, text, transcript, since, deadline=5.0: (_ for _ in ()).throw(
            SI.InputError("no new transcript entry matched")))

    first = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert first["skipped"] is None
    assert first["delivered"] == []
    assert first["collided"] == []
    assert len(first["unconfirmed"]) == 1
    assert first["unconfirmed"][0]["pr"] == PR
    assert MN.queued_notices(CREW) == []
    assert _raw_record(_outbox, CREW, PR)["state"] == "unconfirmed"
    assert len(_live_session) == 1, "the first pass pastes and presses Enter exactly once"

    second = MND.deliver_queued_for_crew(CREW, SLUG, unit)
    assert second == {"delivered": [], "collided": [], "unconfirmed": [], "skipped": None}
    assert len(_live_session) == 1, \
        "a second pass over the same outbox must send no keys and paste nothing"


# --- a malformed outbox line: skipped, logged, the pass goes on ------------


def test_a_malformed_outbox_line_is_skipped_and_logged(_outbox, capsys):
    _queue(_outbox)
    path = _outbox / f"{CREW}.jsonl"
    with open(path, "a") as fh:
        fh.write("not json at all\n")
    notices = MN.queued_notices(CREW)
    assert len(notices) == 1
    assert notices[0]["pr"] == PR
    captured = capsys.readouterr()
    assert "not valid JSON" in captured.err


# --- run_once: every registered crew, one failure confined to its own ------


def test_run_once_continues_past_one_crews_failure(tmp_path, monkeypatch, _outbox):
    registry = {
        SLUG: {
            "class": "project", "display": "Fleet", "owner": "test-owner",
            "home_dir": "<root>/fleet-repo", "dirs": [], "crew": CREW,
            "lifecycle": "active", "products": [], "kb": "local",
            "repos": ["fleet-repo"], "aliases": [], "github_owner": "synthetic-org",
        },
        "widget": {
            "class": "project", "display": "Widget", "owner": "test-owner",
            "home_dir": "<root>/widget-repo", "dirs": [], "crew": "widget-crew",
            "lifecycle": "active", "products": [], "kb": "local",
            "repos": ["widget-repo"], "aliases": [], "github_owner": "synthetic-org",
        },
    }
    p = tmp_path / "two-crew-projects.json"
    p.write_text(json.dumps(registry))
    monkeypatch.setattr(projects, "PROJECTS_JSON", p)
    projects._load_raw.cache_clear()

    _queue(_outbox, crew=CREW)
    _queue(_outbox, crew="widget-crew", pr=99)

    def fake_deliver_queued(crew, slug, unit, *, log=MND._default_log):
        if crew == CREW:
            raise RuntimeError("synthetic failure")
        return {"delivered": [{"repo": "synthetic-org/widget-repo", "pr": 99}],
                "collided": [], "unconfirmed": [], "skipped": None}

    monkeypatch.setattr(MND, "deliver_queued_for_crew", fake_deliver_queued)
    logs: list[str] = []
    summary = MND.run_once(log=logs.append)

    assert "widget-crew" in summary
    assert CREW not in summary
    assert any("synthetic failure" in m for m in logs)


def test_run_once_excludes_a_crew_with_nothing_to_report(
        _outbox, unit, _live_session):
    """A crew whose outbox is empty (or absent) never appears in the
    summary — `deliver_queued_for_crew` returns the all-`None`/empty shape,
    which `run_once` treats as nothing worth reporting."""
    summary = MND.run_once()
    assert CREW not in summary
