"""The harness's own half of the library card (platform/specs/library-card-
client-plan): `agentctl spawn --issue ...` has its harness — never the
dispatched run itself — check out the item and redeem its slip for a
library card before the child ever starts, hold the card's HANDLE outside
the run's own sandbox, and end it at finalize or on either kill path
(platform/decisions/0062: "the agent's own process cannot read or present
the library card").

S7 (PR 5) makes this the DEFAULT: there is no `--library-card` flag any
more (removed this slice) — on a machine with the Individuator installed,
every `--issue` dispatch that launches through `_run_session` takes the
card step below with no flag required. A dispatch with no `--issue` on
such a machine gets a crew-scoped, Library-minted file
(`ops-run-<crew>-token`, `_crew_run_ops_token_file`) rather than the crew's
shared `ops-<crew>-token` — CQ·676's own goal is that no dispatched run
holds that shared credential any more, not that the narrowed one goes
unwritten. The one exception: a crew whose
registry entity differs from the Individuator's account map's entity for
the running uid (`card_status`'s own `entity` answer) takes no card step at
all, on EITHER shape of dispatch, and keeps presenting `ops-<crew>-token`,
recording why (`library_card: entity_account_pending`) — the operator's
2026-11-14 ruling: until a crew's entity has its own account, that crew's
dispatched runs keep presenting the crew's full work-item credential, as
every run does today.

This file's own autouse fixture (`_use_the_real_card_functions`) undoes
`tests/conftest.py`'s own default stub of `IC.card_status`/
`_checkout_and_redeem_card` (there to keep the REST of this suite's many
unrelated `--issue` dispatches from making a real daemon/Library call) —
every test here drives the real functions instead, against a canned
`IC.card_status` answer or `card_library`'s fake Library.
"""
from __future__ import annotations

import io
import json
import types
from pathlib import Path

import pytest

import individuator_client as IC

from test_agentctl import _FakeStreamProc, _mk_run_dir
from test_ops_mcp import _fake_forwarding_request

pytestmark = pytest.mark.usefixtures("_tool_session_scratch_dir_off_the_real_account_home")


@pytest.fixture(autouse=True)
def _use_the_real_card_functions(agentctl, monkeypatch):
    """Undoes `tests/conftest.py`'s own `_default_card_step_succeeds_with_
    no_network_call` for every test in this file — this file IS the test of
    the card step, so it drives the real `IC.card_status`/`_checkout_and_
    redeem_card` rather than the rest of the suite's default stand-ins.
    Requires that conftest fixture to have already stashed `agentctl.
    _real_card_status`/`agentctl._real_checkout_and_redeem_card` — true by
    the time any test runs, since conftest's own autouse fixtures of the
    same (function) scope run before a test module's own."""
    monkeypatch.setattr(agentctl.IC, "card_status", agentctl._real_card_status)
    monkeypatch.setattr(agentctl, "_checkout_and_redeem_card",
                        agentctl._real_checkout_and_redeem_card)


# --- a fake Library for the checkout/release half (mirrors ----------------------
# test_agentctl_grant_materialize.py's `_FakeGrantLibrary`, pared to what this
# file's tests need: POST /items/{id}/checkout and POST /items/{id}/release.


class _Served(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _FakeCardLibrary:
    def __init__(self):
        self.checkout_responses: dict[str, tuple[int, dict]] = {}
        self.checkout_log: list[dict] = []
        self.release_log: list[dict] = []
        self.checkout_tokens: list[str] = []
        self.release_tokens: list[str] = []
        self.unreachable = False
        # Simulates the occurrence this file's timeout/connection-error tests
        # cover (issue_01M8JG6AV9HYS5CYGF3H1TD165): the Library's own
        # `_do_checkout` can take the epic's lease and THEN the response
        # never reaches this client. `checkout_exception`, when set, is
        # raised from `.open()` for a checkout AFTER recording the lease in
        # `leases` (issue_id -> owner) exactly as a real committed-but-
        # unanswered checkout would have. `release_responses` lets a test
        # make the matching release itself fail (a status other than 200).
        self.checkout_exception: Exception | None = None
        self.leases: dict[str, str] = {}
        self.release_responses: dict[str, tuple[int, dict]] = {}

    @staticmethod
    def _bearer_token(req) -> str:
        auth = req.get_header("Authorization") or ""
        return auth[len("Bearer "):] if auth.startswith("Bearer ") else auth

    def open(self, req, timeout=None):
        import urllib.error
        import urllib.parse
        if self.unreachable:
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        parts = urllib.parse.urlsplit(req.full_url)
        method = req.get_method()
        if method == "POST" and parts.path.endswith("/checkout"):
            issue_id = urllib.parse.unquote(parts.path[len("/items/"):-len("/checkout")])
            payload = json.loads(req.data.decode("utf-8")) if req.data else {}
            self.checkout_log.append({"issue_id": issue_id, **payload})
            self.checkout_tokens.append(self._bearer_token(req))
            if self.checkout_exception is not None:
                owner = payload.get("owner")
                if owner:
                    self.leases[issue_id] = owner
                raise self.checkout_exception
            status, body = self.checkout_responses.get(
                issue_id, (404, {"error": "no such item"}))
            if status != 200:
                raise urllib.error.HTTPError(
                    req.full_url, status, "refused", None,
                    io.BytesIO(json.dumps(body).encode("utf-8")))
            return _Served(json.dumps(body).encode("utf-8"))
        if method == "POST" and parts.path.endswith("/release"):
            issue_id = urllib.parse.unquote(parts.path[len("/items/"):-len("/release")])
            payload = json.loads(req.data.decode("utf-8")) if req.data else {}
            self.release_log.append({"issue_id": issue_id, **payload})
            self.release_tokens.append(self._bearer_token(req))
            owner = payload.get("owner")
            status, body = self.release_responses.get(issue_id, (200, {}))
            if status != 200:
                raise urllib.error.HTTPError(
                    req.full_url, status, "refused", None,
                    io.BytesIO(json.dumps(body).encode("utf-8")))
            if self.leases.get(issue_id) == owner:
                del self.leases[issue_id]
            return _Served(b"{}")
        raise AssertionError(f"unexpected request: {method} {parts.path}")


def _grant(*, slip_id: str = "slip_test", claimed: bool = True, unmet_count=None,
          budget: dict | None = None) -> dict:
    out = {"item": {"id": "issue_test"}, "lease": {}, "policy": {}, "claimed": claimed}
    if claimed:
        out["slip_id"] = slip_id
        if budget is not None:
            out["budget"] = budget
    else:
        out["unmet_count"] = 1 if unmet_count is None else unmet_count
        out["hint"] = "judge or correct it under this lease"
    return out


@pytest.fixture
def card_library(agentctl, tmp_path, monkeypatch):
    """Repoints HOME to an empty tmp dir, plants crew `bosun`'s own ops
    token (`repo="agent-platform"`'s crew — the default test registry's own
    real row, `tests/conftest.py`'s `_synthetic_projects_registry_path`, the
    same one `test_agentctl_grant_materialize.py`'s `grant_library` fixture
    relies on with no `rich_registry` marker needed), and swaps the
    Library's fixed-address opener for a fake serving checkout/release."""
    import issue_client
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CONVIVY_SESSION_DIR", raising=False)
    crew_dir = tmp_path / ".orient-control"
    crew_dir.mkdir(parents=True, exist_ok=True)
    (crew_dir / "ops-bosun-token").write_text("test-bosun-crew-token\n")
    fake = _FakeCardLibrary()
    monkeypatch.setattr(issue_client, "pinned_opener", lambda: fake)
    return fake


# --- `_checkout_and_redeem_card` unit tests --------------------------------------


def test_no_crew_refuses_before_any_library_call(agentctl, card_library, monkeypatch):
    monkeypatch.setattr(agentctl.projects, "crew_for_repo", lambda repo, root=None: None)
    with pytest.raises(agentctl._CardRefused, match="no crew"):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="zzz-no-crew-repo", agent_name="coder", profile="p")
    assert card_library.checkout_log == []


def test_a_held_item_409_refuses_as_card_refused_with_no_release(agentctl, card_library):
    """`_checkout_item_grant` raises a bare `SystemExit` for a generic,
    non-ledger 409 ("already claimed") — this is the "held item" case named
    in the plan's own "Tests show" list, and it must read as `_CardRefused`
    here, not propagate uncaught."""
    card_library.checkout_responses["issue_test"] = (409, {"error": "already claimed"})
    with pytest.raises(agentctl._CardRefused, match="already claimed"):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == []


def test_a_checkout_timeout_releases_the_lease_it_may_have_taken(agentctl, card_library):
    """issue_01M8JG6AV9HYS5CYGF3H1TD165: the Library can take the epic's
    lease and then the checkout's own response never reaches this client
    (`_library_post` raises `_LibraryUnreachable`, a `TimeoutError` here).
    This run's own lease, under its own run id, must not be left live
    behind a `card_refused` that never started."""
    card_library.checkout_exception = TimeoutError("timed out")
    with pytest.raises(agentctl._CardRefused, match="unreachable"):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == [{"issue_id": "issue_test", "owner": "run-x"}]
    assert "issue_test" not in card_library.leases


def test_a_checkout_connection_error_releases_the_lease_too(agentctl, card_library):
    card_library.checkout_exception = ConnectionRefusedError("refused")
    with pytest.raises(agentctl._CardRefused, match="unreachable"):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == [{"issue_id": "issue_test", "owner": "run-x"}]
    assert "issue_test" not in card_library.leases


def test_a_release_that_itself_fails_still_names_the_lease_in_the_refusal(
        agentctl, card_library):
    card_library.checkout_exception = TimeoutError("timed out")
    card_library.release_responses["issue_test"] = (500, {"error": "boom"})
    with pytest.raises(agentctl._CardRefused, match="unreachable") as excinfo:
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == [{"issue_id": "issue_test", "owner": "run-x"}]
    assert "issue_test" in str(excinfo.value)
    assert "run-x" in str(excinfo.value)


def test_a_ledger_409_raises_LedgerCapRefused_not_CardRefused(agentctl, card_library):
    card_library.checkout_responses["issue_test"] = (409, {
        "error": "capped", "ledger": {"cap": "soft_cap", "total_usd": 31.42}})
    with pytest.raises(agentctl._LedgerCapRefused):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == []


def test_a_blocked_item_refuses_naming_the_block_and_releases_the_lease(
        agentctl, card_library):
    card_library.checkout_responses["issue_test"] = (200, _grant(claimed=False, unmet_count=2))
    with pytest.raises(agentctl._CardRefused, match="item_blocked"):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == [{"issue_id": "issue_test", "owner": "run-x"}]
    assert card_library.release_tokens == ["test-bosun-crew-token"]


def test_a_missing_slip_id_refuses_and_releases(agentctl, card_library):
    body = _grant()
    del body["slip_id"]
    card_library.checkout_responses["issue_test"] = (200, body)
    with pytest.raises(agentctl._CardRefused, match="slip_id"):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == [{"issue_id": "issue_test", "owner": "run-x"}]


def test_a_failed_redemption_releases_and_ends_the_card(agentctl, card_library, monkeypatch):
    card_library.checkout_responses["issue_test"] = (200, _grant(slip_id="slip_x"))
    ended = []
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(ok=False, reason="slip_expired"))
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=()))
    with pytest.raises(agentctl._CardRefused, match="redeem_failed"):
        agentctl._checkout_and_redeem_card(
            "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")
    assert card_library.release_log == [{"issue_id": "issue_test", "owner": "run-x"}]
    assert ended == [("run-x", "redeem_failed")]


def test_a_successful_redemption_writes_the_handle_file_0600_in_a_0700_dir(
        agentctl, card_library, monkeypatch, tmp_path):
    card_library.checkout_responses["issue_test"] = (200, _grant(slip_id="slip_x"))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="handle-abc", card_id="card_1", protocol_version=1, grant={}))

    handle_file, card_id, slip_id = agentctl._checkout_and_redeem_card(
        "issue_test", "run-x", repo="agent-platform", agent_name="coder", profile="p")

    assert card_id == "card_1"
    assert slip_id == "slip_x"
    assert handle_file == tmp_path / ".orient-control" / "run-cards" / "run-x"
    assert handle_file.read_text() == "handle-abc"
    assert oct(handle_file.stat().st_mode)[-3:] == "600"
    assert oct(handle_file.parent.stat().st_mode)[-3:] == "700"
    # no release here — the harness's own checkout IS the run's own hold on
    # the item, released by `_release_run_leases` at finalize, not here.
    assert card_library.release_log == []
    assert card_library.checkout_log == [
        {"issue_id": "issue_test", "owner": "run-x", "run_id": "run-x",
         "persona": "coder", "profile": "p"}]
    assert card_library.checkout_tokens == ["test-bosun-crew-token"]


# --- the card step inside `_run_session` -----------------------------------------


class _PopenReached(BaseException):
    """Raised by the fake `subprocess.Popen` below instead of starting a
    real process — a `BaseException`, not `Exception`, for the same reason
    `test_individuator_registration.py`'s own `_PopenReached` is: `_run_
    session`'s `proc = _spawn_claude(model)` call site catches bare
    `Exception`, which would otherwise swallow this."""

    def __init__(self, cmd, env):
        self.cmd = cmd
        self.env = env


def _stub_card_status(agentctl, monkeypatch, *, ok: bool = True, served: bool = True,
                      entity: str | None = None):
    """Cans `IC.card_status()`'s answer for a test driving `_run_session`
    through `_drive_carded_run_session` — this file's own autouse fixture
    restores the REAL function, which would otherwise try the real (absent,
    in this sandbox) daemon socket. `served=True, entity=None` (every
    default call below) is "ordinary": served, with no entity to compare,
    so the entity-pending branch is never taken."""
    monkeypatch.setattr(
        agentctl.IC, "card_status",
        lambda **_kw: IC.CardStatusResult(ok=ok, served=served, entity=entity))


def _drive_carded_run_session(agentctl, tmp_path, monkeypatch, *, label: str, issue: str | None,
                              removed_runs: list | None = None,
                              spawn_exc: Exception | None = None,
                              attach_pid_exc: Exception | None = None,
                              agent: dict | None = None):
    """Drive `_run_session` far enough to either refuse at the card step, or
    reach (and stop at) `_spawn_claude`'s `subprocess.Popen` call — the same
    shape `test_individuator_registration.py`'s own `_drive_run_session`
    uses, extended with `--issue`. `repo="agent-platform"` throughout,
    matching `card_library`'s own crew (`bosun`). `issue=None` drives the
    `--issue`-less lane (S7: `ops-run-<crew>-token`, never the card step).

    `spawn_exc`, given, is raised BY the claude-binary `Popen` call itself —
    a plain `Exception`, caught by `_run_session`'s own `except Exception`
    around `proc = _spawn_claude(model)`, unlike `_PopenReached` below (a
    `BaseException`, deliberately not caught there). `attach_pid_exc`, given,
    makes `_spawn_claude` succeed for real (the claude-binary `Popen` call
    goes to the REAL implementation, so the stub script actually runs and
    exits instantly) and raises from `R.attach_pid` instead, past the point
    the child is already running — the race CQ·518's own handler exists for.
    Neither replaces `_PopenReached`'s normal "reached the launch, stop here"
    signal when both are `None`, the existing behaviour every other caller
    of this helper relies on.

    `agent`, given, is passed straight to `_run_session` and mutated in
    place exactly as a real dispatch's own `agent` dict is — a caller that
    keeps its own reference sees whatever the card step wrote onto it
    (`agent["grant"]`) once this returns. Defaults to the same literal dict
    every existing caller already got, unchanged."""
    run_dir = tmp_path / f"run-{label}"
    run_dir.mkdir()
    worktree = tmp_path / f"wt-{label}"
    worktree.mkdir()
    stub = tmp_path / "claude-stub"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)

    real_popen = agentctl.subprocess.Popen

    def _capture_popen(cmd, cwd=None, stdout=None, stderr=None, env=None, stdin=None, **_kw):
        # `agentctl.subprocess` IS the stdlib `subprocess` module (a bare name
        # binding, not a copy), so patching its `Popen` also intercepts every
        # OTHER module's `subprocess.run`/`Popen` call in this same process —
        # including `dispatch_env._git_identity_resolves`'s own harmless `git
        # var GIT_AUTHOR_IDENT` probe, which `_spawn_claude` runs while
        # building the child's environment, before its own claude launch.
        # Only the claude launch itself (this stub binary) is captured; every
        # other call proceeds for real.
        if cmd and str(cmd[0]) == str(stub):
            if spawn_exc is not None:
                raise spawn_exc
            if attach_pid_exc is not None:
                return real_popen(cmd, cwd=cwd, stdout=stdout, stderr=stderr,
                                  env=env, stdin=stdin, **_kw)
            raise _PopenReached(cmd, env)
        return real_popen(cmd, cwd=cwd, stdout=stdout, stderr=stderr, env=env,
                          stdin=stdin, **_kw)

    monkeypatch.setattr(agentctl, "CLAUDE_BIN", str(stub))
    monkeypatch.setattr(agentctl.subprocess, "Popen", _capture_popen)
    monkeypatch.setattr(agentctl, "_run_origin", lambda parent=None: "interactive")
    monkeypatch.setattr(agentctl, "_preflight_python_worktree", lambda wt: None)
    monkeypatch.setattr(agentctl, "_finalize_run", lambda **kw: None)
    monkeypatch.setattr(agentctl.R, "reserve_slot", lambda entry: None)
    if attach_pid_exc is not None:
        def _attach_pid(run_id, pid, pid_started_at=None, **_kw):
            raise attach_pid_exc
        monkeypatch.setattr(agentctl.R, "attach_pid", _attach_pid)
    else:
        monkeypatch.setattr(agentctl.R, "attach_pid",
                            lambda run_id, pid, pid_started_at=None, **_kw: None)
    removed = [] if removed_runs is None else removed_runs
    monkeypatch.setattr(agentctl.R, "remove_run", lambda rid: removed.append(rid) or True)

    args = types.SimpleNamespace(
        agent="coder", task="t", parent=None, dry_run=False, label=None,
        model=None, reason=None, issue=issue)
    if agent is None:
        agent = {"body": "sys", "model_alias": "sonnet"}
    rc = None
    popen_call = None
    try:
        rc = agentctl._run_session(
            args=args, agent=agent,
            run_id=f"run-{label}", run_dir=run_dir, worktree=worktree,
            profile="agent-platform/daytime", repo="agent-platform",
            started_at="2026-06-11T00:00:00Z", user_prompt="u")
    except _PopenReached as e:
        popen_call = e
    return run_dir, worktree, rc, popen_call


def test_a_no_issue_dispatch_gets_the_run_scoped_file_and_sends_no_checkout(
        agentctl, tmp_path, monkeypatch, card_library):
    """S7's own default-on switch, the `--issue`-less lane: on a machine with
    the Individuator installed (every test here, via `tests/conftest.py`'s
    own stub), a dispatch with no `--issue` sends no checkout at all and
    gets `ops-run-<crew>-token` — the Library-minted credential narrowed
    off `item.claim`/`item.resolve` — never the crew's shared
    `ops-<crew>-token`."""
    _stub_card_status(agentctl, monkeypatch)
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="noissue", issue=None)
    assert rc is None
    assert popen_call is not None
    assert card_library.checkout_log == []
    config = json.loads(popen_call.cmd[popen_call.cmd.index("--mcp-config") + 1])
    ops_env = config["mcpServers"]["ops"]["env"]
    assert "ORIENT_OPS_CARD_HANDLE_FILE" not in ops_env
    assert ops_env["ORIENT_OPS_CREW_TOKEN_FILE"] == str(
        tmp_path / ".orient-control" / "ops-run-bosun-token")
    assert not (tmp_path / ".orient-control" / "ops-run-bosun-token").exists()
    assert "library_card" not in json.loads((run_dir / "meta.json").read_text())
    haystack = "\n".join(list(popen_call.cmd) + [f"{k}={v}" for k, v in (popen_call.env or {}).items()])
    assert "ops-bosun-token" not in haystack


def test_a_not_installed_machine_keeps_the_crew_file_for_a_no_issue_dispatch(
        agentctl, tmp_path, monkeypatch, card_library):
    """With no Individuator installed at all, nothing changes: a no-item
    dispatch keeps `ops-<crew>-token`, and meta.json records `not_
    installed`."""
    monkeypatch.setattr(agentctl.IC, "individuator_installed", lambda *_a, **_kw: False)
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="notinstalled-noissue", issue=None)
    assert rc is None
    assert popen_call is not None
    assert card_library.checkout_log == []
    config = json.loads(popen_call.cmd[popen_call.cmd.index("--mcp-config") + 1])
    ops_env = config["mcpServers"]["ops"]["env"]
    assert "ORIENT_OPS_CARD_HANDLE_FILE" not in ops_env
    assert ops_env["ORIENT_OPS_CREW_TOKEN_FILE"] == str(
        tmp_path / ".orient-control" / "ops-bosun-token")
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["library_card"] == "not_installed"


def test_a_not_installed_machine_is_carded_for_neither_shape_of_dispatch(
        agentctl, tmp_path, monkeypatch, card_library):
    """Same machine state, an `--issue` dispatch: still no card step, still
    `ops-<crew>-token`, still `not_installed` — the plan's own "item and
    no-item runs alike" line."""
    monkeypatch.setattr(agentctl.IC, "individuator_installed", lambda *_a, **_kw: False)
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="notinstalled-issue", issue="issue_card")
    assert rc is None
    assert popen_call is not None
    assert card_library.checkout_log == []
    config = json.loads(popen_call.cmd[popen_call.cmd.index("--mcp-config") + 1])
    ops_env = config["mcpServers"]["ops"]["env"]
    assert "ORIENT_OPS_CARD_HANDLE_FILE" not in ops_env
    assert ops_env["ORIENT_OPS_CREW_TOKEN_FILE"] == str(
        tmp_path / ".orient-control" / "ops-bosun-token")
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["library_card"] == "not_installed"


def test_an_entity_mismatch_sends_no_checkout_and_keeps_the_crew_file(
        agentctl, tmp_path, monkeypatch, card_library):
    """The entity exception (the plan's gap section; the operator's ruling,
    2026-11-14): the daemon reports an entity that differs from the crew's
    own registered entity (`"default"`, this suite's synthetic `bosun`
    row) — no checkout, no redemption, `ops-<crew>-token`, and meta.json
    records why."""
    _stub_card_status(agentctl, monkeypatch, entity="a-different-entity")
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="entitypending", issue="issue_card")
    assert rc is None
    assert popen_call is not None
    assert card_library.checkout_log == []
    config = json.loads(popen_call.cmd[popen_call.cmd.index("--mcp-config") + 1])
    ops_env = config["mcpServers"]["ops"]["env"]
    assert "ORIENT_OPS_CARD_HANDLE_FILE" not in ops_env
    assert ops_env["ORIENT_OPS_CREW_TOKEN_FILE"] == str(
        tmp_path / ".orient-control" / "ops-bosun-token")
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["library_card"] == "entity_account_pending"


def test_an_entity_mismatch_applies_with_no_issue_too(
        agentctl, tmp_path, monkeypatch, card_library):
    """The operator's ruling names EVERY run of an entity-pending crew, not
    only `--issue` dispatches — a no-item dispatch also keeps `ops-<crew>-
    token` rather than falling to `ops-run-<crew>-token`."""
    _stub_card_status(agentctl, monkeypatch, entity="a-different-entity")
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="entitypending-noissue", issue=None)
    assert rc is None
    assert popen_call is not None
    assert card_library.checkout_log == []
    config = json.loads(popen_call.cmd[popen_call.cmd.index("--mcp-config") + 1])
    ops_env = config["mcpServers"]["ops"]["env"]
    assert ops_env["ORIENT_OPS_CREW_TOKEN_FILE"] == str(
        tmp_path / ".orient-control" / "ops-bosun-token")
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["library_card"] == "entity_account_pending"


def test_matching_entities_still_card_the_dispatch(
        agentctl, tmp_path, monkeypatch, card_library):
    """The daemon's entity equals the crew's own registered entity
    (`"default"`) — carded, exactly as the null-entity case is."""
    card_library.checkout_responses["issue_card"] = (200, _grant(slip_id="slip_ok"))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="HANDLE-match", card_id="card_match",
            protocol_version=1, grant={}))
    _stub_card_status(agentctl, monkeypatch, entity="default")

    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="entitymatch", issue="issue_card")

    assert rc is None
    assert popen_call is not None
    config = json.loads(popen_call.cmd[popen_call.cmd.index("--mcp-config") + 1])
    ops_env = config["mcpServers"]["ops"]["env"]
    assert ops_env["ORIENT_OPS_CARD_HANDLE_FILE"] == str(
        tmp_path / ".orient-control" / "run-cards" / "run-entitymatch")
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["library_card"] == "held"


def test_the_card_steps_own_cap_usd_corrects_cost_cap_source_to_grant(
        agentctl, tmp_path, monkeypatch, card_library):
    """`_had_grant_before_card` (E1, issue_01M7VJGHDMSGZ3CR21VGB1PJXB round
    1): a carded `--issue` dispatch that carries no grant before the card
    step gets meta.json's `cost_cap_source` corrected to "grant" once the
    checkout response's own `budget.cap_usd` sets one on `agent["grant"]` —
    and that grant carries exactly this cap, which `_run_cost_cap_for_agent`
    reads back. Fails against the unfixed code (the correction dropped):
    meta.json's `cost_cap_source` would stay whatever the early, pre-card
    write recorded for a subscription model ("none"), never "grant"."""
    card_library.checkout_responses["issue_card"] = (
        200, _grant(slip_id="slip_cap", budget={"cap_usd": 7.5}))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="HANDLE-cap", card_id="card_cap",
            protocol_version=1, grant={}))
    _stub_card_status(agentctl, monkeypatch)
    agent = {"body": "sys", "model_alias": "sonnet"}

    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="capcorrect", issue="issue_card",
        agent=agent)

    assert rc is None
    assert popen_call is not None
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["cost_cap_source"] == "grant"
    assert agent.get("grant") == {"budget": {"cap_usd": 7.5}}


def test_a_grant_already_held_before_the_card_step_keeps_its_own_source_and_cap(
        agentctl, tmp_path, monkeypatch, card_library):
    """The counter-case: a dispatch that already carries a grant BEFORE the
    card step (a `--materialize-from-grant` redemption's own grant, mirrored
    here by handing `_run_session` an `agent` dict that already has one) —
    `_had_grant_before_card` is True, so the correction above never fires,
    and `_checkout_and_redeem_card`'s own guard (`not agent.get("grant")`)
    never lets the card step's DIFFERENT `budget.cap_usd` overwrite it.
    meta.json's `cost_cap_source` was already "grant" from the early,
    pre-card write and stays that way; the agent's own cap (3.0) survives
    the card step's own, different cap (99.0) untouched."""
    card_library.checkout_responses["issue_card"] = (
        200, _grant(slip_id="slip_other", budget={"cap_usd": 99.0}))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="HANDLE-other", card_id="card_other",
            protocol_version=1, grant={}))
    _stub_card_status(agentctl, monkeypatch)
    agent = {"body": "sys", "model_alias": "sonnet",
            "grant": {"budget": {"cap_usd": 3.0}}}

    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="capkept", issue="issue_card",
        agent=agent)

    assert rc is None
    assert popen_call is not None
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["cost_cap_source"] == "grant"
    assert agent["grant"] == {"budget": {"cap_usd": 3.0}}


def test_card_status_served_false_refuses_card_unavailable_with_no_checkout(
        agentctl, tmp_path, monkeypatch, card_library):
    """`card_status` answering `served=False` refuses the dispatch outright
    (`card_unavailable`) — it never falls back to the crew file (the plan's
    own line)."""
    _stub_card_status(agentctl, monkeypatch, served=False)
    removed: list = []
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="cardunavailable", issue="issue_card",
        removed_runs=removed)
    assert rc == 2
    assert popen_call is None
    assert removed == ["run-cardunavailable"]
    assert card_library.checkout_log == []
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "card_unavailable"


def test_a_successful_card_step_reaches_spawn_claude_with_the_handle_file_and_no_crew_file(
        agentctl, tmp_path, monkeypatch, card_library):
    card_library.checkout_responses["issue_card"] = (200, _grant(slip_id="slip_ok"))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="HANDLE-SECRET-xyz", card_id="card_ok",
            protocol_version=1, grant={}))
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []

    run_dir, worktree, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="ok", issue="issue_card",
        removed_runs=removed)

    assert rc is None
    assert popen_call is not None
    assert removed == [], "the slot must not be released on a successful card step"

    assert card_library.checkout_log == [
        {"issue_id": "issue_card", "owner": "run-ok", "run_id": "run-ok",
         "persona": "coder", "profile": "agent-platform/daytime"}]
    assert card_library.checkout_tokens == ["test-bosun-crew-token"]
    assert card_library.release_log == []

    expected_handle_file = tmp_path / ".orient-control" / "run-cards" / "run-ok"
    config = json.loads(popen_call.cmd[popen_call.cmd.index("--mcp-config") + 1])
    ops_env = config["mcpServers"]["ops"]["env"]
    assert ops_env["ORIENT_OPS_CARD_HANDLE_FILE"] == str(expected_handle_file)
    assert "ORIENT_OPS_CREW_TOKEN_FILE" not in ops_env

    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["library_card"] == "held"
    assert meta["card_id"] == "card_ok"
    assert meta["slip_id"] == "slip_ok"

    # The handle appears in no file under the run's own directory or
    # worktree, nor in argv or the captured environment — never under
    # `.orient-control`, which legitimately holds the handle file outside
    # the run's own sandbox. slip_id is excluded from this scan at
    # meta.json alone (E3·9, issue_01M8DV3MWHXBQFXWG58Q91E8RP): recorded
    # there deliberately, at card redeem, so `_finalize_run` can read it
    # back for the Library's docs-consulted post — everywhere else it must
    # still never appear. A planted control string proves this scoped scan
    # itself can find something.
    control = "CONTROL-STRING-proves-the-scan-works-7f3a"
    (run_dir / "control-marker.txt").write_text(control)
    found_control = False
    meta_path = run_dir / "meta.json"
    for base in (run_dir, worktree):
        for path in Path(base).rglob("*"):
            if path.is_file():
                text = path.read_bytes().decode("utf-8", errors="replace")
                assert "HANDLE-SECRET-xyz" not in text, f"handle leaked into {path}"
                if path != meta_path:
                    assert "slip_ok" not in text, f"slip_id leaked into {path}"
                if control in text:
                    found_control = True
    assert found_control, "the scoped scan itself must be able to find a planted string"
    assert "HANDLE-SECRET-xyz" not in " ".join(str(c) for c in popen_call.cmd)
    for key, value in (popen_call.env or {}).items():
        assert "HANDLE-SECRET-xyz" not in str(value), f"handle leaked into env var {key}"

    # CQ·676's own goal: no dispatched run holds the crew's full shared
    # credential any more — the carded dispatch's argv/env must never name
    # it either, only the card handle file.
    haystack = "\n".join(list(popen_call.cmd) + [f"{k}={v}" for k, v in (popen_call.env or {}).items()])
    assert "ops-bosun-token" not in haystack


def test_a_blocked_item_refuses_with_no_child_and_releases(
        agentctl, tmp_path, monkeypatch, card_library):
    card_library.checkout_responses["issue_blocked"] = (200, _grant(claimed=False, unmet_count=3))
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="blocked", issue="issue_blocked",
        removed_runs=removed)
    assert rc == 2
    assert popen_call is None
    assert removed == ["run-blocked"]
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "card_refused"
    assert "item_blocked" in outcome["error_reason"]
    assert card_library.release_log == [{"issue_id": "issue_blocked", "owner": "run-blocked"}]


def test_a_held_item_409_refuses_with_no_child_and_no_release(
        agentctl, tmp_path, monkeypatch, card_library):
    card_library.checkout_responses["issue_held"] = (409, {"error": "already claimed"})
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="held", issue="issue_held",
        removed_runs=removed)
    assert rc == 2
    assert popen_call is None
    assert removed == ["run-held"]
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "card_refused"
    assert "already claimed" in outcome["error_reason"]
    assert card_library.release_log == []


def test_a_ledger_409_records_project_cap_refused(
        agentctl, tmp_path, monkeypatch, card_library):
    card_library.checkout_responses["issue_capped"] = (409, {
        "error": "the ledger for 'agent-platform' has reached its soft_cap",
        "ledger": {"cap": "soft_cap", "total_usd": 31.42}})
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="capped", issue="issue_capped",
        removed_runs=removed)
    assert rc == 2
    assert popen_call is None
    assert removed == ["run-capped"]
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "project_cap_refused"
    assert card_library.release_log == []


def test_a_failed_redemption_refuses_releases_and_ends_the_card(
        agentctl, tmp_path, monkeypatch, card_library):
    card_library.checkout_responses["issue_redeemfail"] = (200, _grant(slip_id="slip_bad"))
    ended: list = []
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(ok=False, reason="slip_expired"))
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=()))
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []
    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="redeemfail", issue="issue_redeemfail",
        removed_runs=removed)
    assert rc == 2
    assert popen_call is None
    assert removed == ["run-redeemfail"]
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "card_refused"
    assert "redeem_failed" in outcome["error_reason"]
    assert card_library.release_log == [{"issue_id": "issue_redeemfail", "owner": "run-redeemfail"}]
    assert ended == [("run-redeemfail", "redeem_failed")]


# --- a spawn failure PAST the card step strands neither the card nor its lease --


def test_spawn_preflight_failure_after_a_card_ends_the_card_and_releases_the_lease(
        agentctl, tmp_path, monkeypatch, card_library):
    """Security review, PR #1170 round 2: the card step succeeds and
    `_spawn_claude` then raises (the 2026-09-03 locked-keychain shape this
    handler's own comment records) — the run still returns bare with
    `errored`, same as before this fix, but must no longer leave its card or
    its item lease behind: the same cleanup `_finalize_run` and
    `_terminate_run`'s own kill paths already give every other ending."""
    card_library.checkout_responses["issue_spawnfail"] = (200, _grant(slip_id="slip_sf"))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="HANDLE-sf", card_id="card_sf", protocol_version=1, grant={}))
    ended: list = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_sf",)))
    released: list = []
    monkeypatch.setattr(
        agentctl, "_release_run_leases",
        lambda run_id, repo: released.append((run_id, repo)))
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []

    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="spawnfail", issue="issue_spawnfail",
        removed_runs=removed, spawn_exc=OSError("locked keychain"))

    assert rc == 2
    assert popen_call is None
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "errored"
    assert "spawn preflight failed" in outcome["error_reason"]
    assert released == [("run-spawnfail", "agent-platform")]
    assert ended == [("run-spawnfail", "spawn_preflight_failed")]
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["card_ids_ended"] == ["card_sf"]
    assert removed == ["run-spawnfail"]


def test_spawn_preflight_failure_with_no_card_makes_neither_call(
        agentctl, tmp_path, monkeypatch, card_library):
    """The same `_spawn_claude` failure, with no `--library-card`, makes
    neither the lease-release nor the card-end call — there is nothing of
    either to clean up, and this path must not newly reach the Library or
    the Individuator daemon for a dispatch that never asked for a card."""
    released: list = []
    monkeypatch.setattr(
        agentctl, "_release_run_leases",
        lambda run_id, repo: released.append((run_id, repo)))
    ended: list = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)))
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []

    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="spawnfailnocard", issue=None,
        removed_runs=removed, spawn_exc=OSError("locked keychain"))

    assert rc == 2
    assert popen_call is None
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "errored"
    assert released == []
    assert ended == []
    assert removed == ["run-spawnfailnocard"]


def test_registry_lost_after_a_card_ends_the_card_and_releases_the_lease(
        agentctl, tmp_path, monkeypatch, card_library):
    """Same reason, one call up (CQ·518): `R.attach_pid` raising `KeyError`
    past the card step — the reservation reaped before attach, with the
    child already running for real — must leave neither the card nor the
    lease behind either. `os.getpgid` is stubbed to raise so this never
    attempts a real `killpg`, same posture `test_agentctl.py`'s own
    `_terminate_run` tests use for an untracked test pid."""
    card_library.checkout_responses["issue_reglost"] = (200, _grant(slip_id="slip_rl"))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="HANDLE-rl", card_id="card_rl", protocol_version=1, grant={}))
    ended: list = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_rl",)))
    released: list = []
    monkeypatch.setattr(
        agentctl, "_release_run_leases",
        lambda run_id, repo: released.append((run_id, repo)))

    def _no_real_pgid(pid):
        raise ProcessLookupError
    monkeypatch.setattr(agentctl.os, "getpgid", _no_real_pgid)
    _stub_card_status(agentctl, monkeypatch)
    removed: list = []

    run_dir, _wt, rc, popen_call = _drive_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="reglost", issue="issue_reglost",
        removed_runs=removed, attach_pid_exc=KeyError("reservation reaped"))

    assert rc == 2
    assert popen_call is None
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "registry_lost"
    assert released == [("run-reglost", "agent-platform")]
    assert ended == [("run-reglost", "registry_lost")]
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["card_ids_ended"] == ["card_rl"]


# --- `_end_run_cards_best_effort` unit tests -------------------------------------


def test_end_run_cards_best_effort_is_a_no_op_with_no_handle_file(agentctl, tmp_path, monkeypatch):
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    called = []
    monkeypatch.setattr(agentctl.IC, "end_run_cards",
                        lambda *a, **kw: called.append((a, kw)))
    result = agentctl._end_run_cards_best_effort("run-nocards", "run_ended:completed")
    assert result is None
    assert called == []


def test_end_run_cards_best_effort_ends_the_card_and_deletes_the_file(
        agentctl, tmp_path, monkeypatch):
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-x")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")
    calls = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: calls.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_1",)))

    result = agentctl._end_run_cards_best_effort("run-x", "killed")

    assert calls == [("run-x", "killed")]
    assert result.ok is True
    assert result.card_ids == ("card_1",)
    assert not handle_file.exists()


def test_end_run_cards_best_effort_tolerates_a_down_daemon(agentctl, tmp_path, monkeypatch):
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-x")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")

    def _boom(run_id, reason):
        raise RuntimeError("daemon down")
    monkeypatch.setattr(agentctl.IC, "end_run_cards", _boom)

    result = agentctl._end_run_cards_best_effort("run-x", "killed")

    assert result is None
    assert not handle_file.exists(), "the file is still cleaned up despite the daemon failing"


# --- `_finalize_run` ends the card with its reason -------------------------------


def test_finalize_ends_the_card_records_card_ids_and_deletes_the_handle_file(
        agentctl, tmp_path, monkeypatch):
    rd, wt = _mk_run_dir(tmp_path)
    monkeypatch.setattr(agentctl, "_changed_files", lambda *a: ([], [], []))
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-test")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")
    ended = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_1",)))

    agentctl._finalize_run(
        run_dir=rd, worktree=wt, run_id="run-test", exit_code=0, final_event=None,
        profile="agent-platform/daytime", agent={"model_alias": "opus"},
    )

    assert ended == [("run-test", "run_ended:completed")]
    assert not handle_file.exists()
    meta = json.loads((rd / "meta.json").read_text())
    assert meta["card_ids_ended"] == ["card_1"]


def test_finalize_records_revoke_failed_cards_separately_from_ended_ones(
        agentctl, tmp_path, monkeypatch):
    """issue_01M7M3FSQ7GA3GQV6RCM864FRC: a card whose revocation the daemon
    could not confirm is recorded under `card_ids_revoke_failed`, not
    `card_ids_ended` — the bug this closes reported such a card as ended,
    leaving it live at the Library with nothing to retry it."""
    rd, wt = _mk_run_dir(tmp_path)
    monkeypatch.setattr(agentctl, "_changed_files", lambda *a: ([], [], []))
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-test")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: IC.EndRunCardsResult(
            ok=True, card_ids=("card_1",), revoke_failed=("card_2",)))

    agentctl._finalize_run(
        run_dir=rd, worktree=wt, run_id="run-test", exit_code=0, final_event=None,
        profile="agent-platform/daytime", agent={"model_alias": "opus"},
    )

    meta = json.loads((rd / "meta.json").read_text())
    assert meta["card_ids_ended"] == ["card_1"]
    assert meta["card_ids_revoke_failed"] == ["card_2"]


def test_finalize_makes_no_card_call_at_all_with_no_handle_file(agentctl, tmp_path, monkeypatch):
    rd, wt = _mk_run_dir(tmp_path)
    monkeypatch.setattr(agentctl, "_changed_files", lambda *a: ([], [], []))
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    called = []
    monkeypatch.setattr(agentctl.IC, "end_run_cards",
                        lambda *a, **kw: called.append((a, kw)))

    agentctl._finalize_run(
        run_dir=rd, worktree=wt, run_id="run-test", exit_code=0, final_event=None,
        profile="agent-platform/daytime", agent={"model_alias": "opus"},
    )

    assert called == []
    meta = json.loads((rd / "meta.json").read_text())
    assert "card_ids_ended" not in meta


def test_finalize_is_not_stopped_by_a_down_daemon(agentctl, tmp_path, monkeypatch):
    """A daemon that is down does not stop finalize (platform/specs/
    library-card-client-plan PR 3's own "Tests show" list) — `exit_code`/
    `exit_status` and the rest of finalize's bookkeeping still complete."""
    rd, wt = _mk_run_dir(tmp_path)
    monkeypatch.setattr(agentctl, "_changed_files", lambda *a: ([], [], []))
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-test")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")

    def _boom(run_id, reason):
        raise RuntimeError("daemon down")
    monkeypatch.setattr(agentctl.IC, "end_run_cards", _boom)

    agentctl._finalize_run(
        run_dir=rd, worktree=wt, run_id="run-test", exit_code=0, final_event=None,
        profile="agent-platform/daytime", agent={"model_alias": "opus"},
    )

    outcome = json.loads((rd / "outcome.json").read_text())
    assert outcome["exit_status"] == "completed"


def test_finalize_posts_to_the_reporting_credential_unaffected_by_a_card(
        agentctl, tmp_path, monkeypatch):
    """Spend stays on the reporting credential, unchanged by this plan: the
    ledger post's own call and arguments are unaffected by whether the run
    held a card."""
    rd, wt = _mk_run_dir(tmp_path)
    monkeypatch.setattr(agentctl, "_changed_files", lambda *a: ([], [], []))
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-test")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")
    monkeypatch.setattr(agentctl.IC, "end_run_cards",
                        lambda run_id, reason: IC.EndRunCardsResult(ok=True, card_ids=()))
    ledger_calls = []
    monkeypatch.setattr(agentctl, "_post_run_to_ledger",
                        lambda **kw: ledger_calls.append(kw))

    agentctl._finalize_run(
        run_dir=rd, worktree=wt, run_id="run-test", exit_code=0, final_event=None,
        profile="agent-platform/daytime", agent={"model_alias": "opus"},
        repo="agent-platform", model="claude-opus", agent_name="coder", issue="issue_x",
    )

    assert len(ledger_calls) == 1
    assert ledger_calls[0]["repo"] == "agent-platform"
    assert ledger_calls[0]["model"] == "claude-opus"
    assert ledger_calls[0]["issue"] == "issue_x"


# --- `_terminate_run`'s two kill paths end the card with "killed" ---------------


def test_terminate_run_already_gone_branch_ends_the_card_with_killed(
        agentctl, tmp_path, monkeypatch):
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-killme")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")
    ended = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_1",)))

    monkeypatch.setattr(agentctl, "RUNS_ROOT", tmp_path)
    run_dir = tmp_path / "2026-07-19" / "run-killme"
    run_dir.mkdir(parents=True)
    (run_dir / "meta.json").write_text(json.dumps({
        "run_id": "run-killme", "agent": "bug-fixer", "task": "t",
        "started_at": "2026-07-19T00:00:00Z", "ended_at": None,
        "repo": "agent-platform", "worktree": str(tmp_path), "profile": "p",
        "model": "claude-sonnet-4-6", "origin": "scheduled", "pid": 4242,
    }))
    monkeypatch.setattr(agentctl.R, "get_run",
                        lambda rid: {"pid": 4242, "repo": "agent-platform"})
    monkeypatch.setattr(agentctl.R, "remove_run", lambda rid: True)

    def _fake_kill(pid, sig):
        raise ProcessLookupError
    monkeypatch.setattr(agentctl.os, "kill", _fake_kill)

    rc = agentctl._terminate_run("run-killme", False)

    assert rc == 0
    assert ended == [("run-killme", "killed")]
    assert not handle_file.exists()


def test_terminate_run_sigterm_poll_branch_ends_the_card_with_killed(
        agentctl, tmp_path, monkeypatch):
    import signal

    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    handle_file = agentctl._run_card_handle_file("run-killme2")
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("h")
    ended = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_1",)))

    monkeypatch.setattr(agentctl, "RUNS_ROOT", tmp_path)
    run_dir = tmp_path / "2026-07-19" / "run-killme2"
    run_dir.mkdir(parents=True)
    (run_dir / "meta.json").write_text(json.dumps({
        "run_id": "run-killme2", "agent": "bug-fixer", "task": "t",
        "started_at": "2026-07-19T00:00:00Z", "ended_at": None,
        "repo": "agent-platform", "worktree": str(tmp_path), "profile": "p",
        "model": "claude-sonnet-4-6", "origin": "scheduled", "pid": 4343,
    }))
    monkeypatch.setattr(agentctl.R, "get_run",
                        lambda rid: {"pid": 4343, "repo": "agent-platform"})
    monkeypatch.setattr(agentctl.R, "remove_run", lambda rid: True)
    monkeypatch.setattr(agentctl.time, "sleep", lambda s: None)

    def _fake_getpgid(pid):
        raise ProcessLookupError
    monkeypatch.setattr(agentctl.os, "getpgid", _fake_getpgid)

    state = {"sigterm_sent": False}

    def _fake_kill(pid, sig):
        assert pid == 4343
        if sig == signal.SIGTERM:
            state["sigterm_sent"] = True
            return None
        assert sig == 0
        if state["sigterm_sent"]:
            raise ProcessLookupError
        return None
    monkeypatch.setattr(agentctl.os, "kill", _fake_kill)

    rc = agentctl._terminate_run("run-killme2", False)

    assert rc == 0
    assert state["sigterm_sent"], "the SIGTERM-then-poll branch was never reached"
    assert ended == [("run-killme2", "killed")]
    assert not handle_file.exists()


def test_terminate_run_makes_no_card_call_with_no_handle_file(agentctl, tmp_path, monkeypatch):
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    called = []
    monkeypatch.setattr(agentctl.IC, "end_run_cards",
                        lambda *a, **kw: called.append((a, kw)))

    monkeypatch.setattr(agentctl, "RUNS_ROOT", tmp_path)
    run_dir = tmp_path / "2026-07-19" / "run-nocard"
    run_dir.mkdir(parents=True)
    (run_dir / "meta.json").write_text(json.dumps({
        "run_id": "run-nocard", "agent": "bug-fixer", "task": "t",
        "started_at": "2026-07-19T00:00:00Z", "ended_at": None,
        "repo": "agent-platform", "worktree": str(tmp_path), "profile": "p",
        "model": "claude-sonnet-4-6", "origin": "scheduled", "pid": 4444,
    }))
    monkeypatch.setattr(agentctl.R, "get_run",
                        lambda rid: {"pid": 4444, "repo": "agent-platform"})
    monkeypatch.setattr(agentctl.R, "remove_run", lambda rid: True)

    def _fake_kill(pid, sig):
        raise ProcessLookupError
    monkeypatch.setattr(agentctl.os, "kill", _fake_kill)

    rc = agentctl._terminate_run("run-nocard", False)

    assert rc == 0
    assert called == []


# --- E15·5: a live run's card survives a change in the project's -----------------
# accumulated spend (issue_01M3VRF28KEGZBHZFQT06VM0JF). The Library alone holds a
# project's accumulated spend and judges its own thresholds; a slip carries only a
# per-run cap (platform/specs/library-card-client-plan, "What this leaves to
# others": "No code here reads the total"). The tests above stop short of this —
# `_drive_carded_run_session` stops at the Popen call and stubs `_finalize_run`
# out entirely, so none of them ever reaches the `end_run_cards` call this pins
# (`_finalize_run`'s own `run_ended:<exit_status>` call, the only place a normal
# completion ends a card).


def _drive_full_carded_run_session(agentctl, tmp_path, monkeypatch, *, label,
                                    model_alias, gateway_spend_usd=None):
    """Like `_drive_carded_run_session` above, except the `claude`-stub binary
    actually runs (for real) to completion and `_finalize_run` runs for real
    too — the only way to reach its own `end_run_cards` call. `_changed_files`,
    lease release and the model-resolution/spend-ledger Archives posts are
    stubbed: none of those is what this test pins, and each would otherwise
    need either a real git worktree or a real network call neither of which
    this test provides (`_post_run_to_ledger`/`_post_model_resolution_signal`
    are both already best-effort/no-ops here with no Library credential on
    disk, but stubbing them keeps this test from depending on that absence)."""
    run_dir = tmp_path / f"run-{label}"
    run_dir.mkdir()
    worktree = tmp_path / f"wt-{label}"
    worktree.mkdir()
    stub = tmp_path / f"claude-stub-{label}"
    stub.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' '{\"type\":\"result\",\"subtype\":\"success\"}'\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    if gateway_spend_usd is not None:
        (run_dir / "gateway_spend.jsonl").write_text(json.dumps(
            {"usd": gateway_spend_usd, "tokens_in": 1000, "tokens_out": 200,
             "ts": "2026-11-16T00:00:00Z"}) + "\n")

    monkeypatch.setattr(agentctl, "CLAUDE_BIN", str(stub))
    monkeypatch.setattr(agentctl, "_run_origin", lambda parent=None: "interactive")
    monkeypatch.setattr(agentctl, "_gateway_virtual_key", lambda: "vk-test")
    monkeypatch.setattr(agentctl, "_gateway_url", lambda: "http://127.0.0.1:9")
    monkeypatch.setattr(agentctl, "_preflight_python_worktree", lambda wt: None)
    monkeypatch.setattr(agentctl, "_changed_files", lambda *a: ([], [], []))
    monkeypatch.setattr(agentctl, "_release_run_leases", lambda run_id, repo: None)
    monkeypatch.setattr(agentctl, "_post_run_to_ledger", lambda **kw: None)
    monkeypatch.setattr(agentctl, "_post_model_resolution_signal", lambda **kw: None)
    monkeypatch.setattr(agentctl.R, "reserve_slot", lambda entry: None)
    monkeypatch.setattr(agentctl.R, "attach_pid",
                        lambda run_id, pid, pid_started_at=None, **_kw: None)
    monkeypatch.setattr(agentctl.R, "remove_run", lambda rid: True)

    args = types.SimpleNamespace(
        agent="coder", task="t", parent=None, dry_run=False, label=None,
        model=None, reason=None, issue="issue_card", review_sha=None, trial=None)
    rc = agentctl._run_session(
        args=args, agent={"body": "sys", "model_alias": model_alias},
        run_id=f"run-{label}", run_dir=run_dir, worktree=worktree,
        profile="agent-platform/daytime", repo="agent-platform",
        started_at="2026-06-11T00:00:00Z", user_prompt="u")
    return run_dir, worktree, rc


@pytest.mark.usefixtures("_ledger_refusal_marker_off_the_real_account_home")
def test_a_carded_runs_card_survives_a_change_in_the_projects_accumulated_spend(
        agentctl, tmp_path, monkeypatch, card_library, mcp_ops_server):
    """The project's accumulated spend moving mid-run — simulated here as the
    harness's own live ledger-delta post (`_post_live_ledger_delta`, E1·6)
    getting back the Library's `disproportionate` answer, its own wording for
    a report that would put a project over its threshold — must neither kill
    the child nor end its card early. Only `_finalize_run`'s own `run_ended:
    <exit_status>` call, reached after the child has already exited on its
    own, may do either.

    `_ledger_refusal_marker_off_the_real_account_home` redirects the real
    dispatch code this test drives (`_post_live_ledger_delta` ->
    `ledger.record_disproportionate_refusal` on the `"disproportionate"`
    answer below) off the real account home: unredirected, it writes a
    refusal marker under THIS machine's own `~/.local/state/agent-platform/
    ledger-refusals` the same way CQ·138's tool-session fixture exists for
    `create_tool_session_scratch_dir`.

    Fails against a change that makes the harness react to this signal by
    killing the run or ending its card from inside the drain loop: `rc` would
    stop being 0, `ended` would gain an early entry (or more than one), or the
    `mid_run_checks`/handle-file assertions below — taken from INSIDE the
    live-ledger-post callback, i.e. strictly before `proc.wait()` and
    `_finalize_run` — would see the card already gone."""
    card_library.checkout_responses["issue_card"] = (200, _grant(slip_id="slip_spend"))
    monkeypatch.setattr(
        agentctl.IC, "redeem_card",
        lambda slip_id, run_id: IC.RedeemCardResult(
            ok=True, handle="HANDLE-spend", card_id="card_spend",
            protocol_version=1, grant={}))
    _stub_card_status(agentctl, monkeypatch)
    ended = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_spend",)))
    monkeypatch.setattr(agentctl, "_COST_PARTIAL_WRITE_INTERVAL_S", 0.0)
    monkeypatch.setattr(agentctl, "_COST_CHECK_INTERVAL_S", 0.0)

    run_id = "run-spendmoved"
    handle_file = tmp_path / ".orient-control" / "run-cards" / run_id

    import issue_client
    mid_run_checks = []

    def _fake_post_ledger_entry(product, usd, *, run_id, dedup_key, lane, **kw):
        # "While the child is running": this fires from `_stream_transcript`'s
        # own drain loop, strictly before `proc.wait()`/`_finalize_run` — the
        # card handle file must still be on disk, and a carded mcp-ops-server
        # call made right now (reusing test_ops_mcp.py's own carded-call
        # seams) must still go out presenting it.
        assert ended == [], "the card must not have been ended yet"
        assert handle_file.exists(), "the card handle must still exist mid-run"
        seen = []
        _fake_forwarding_request(
            mcp_ops_server, monkeypatch, capture=seen,
            body=json.dumps({"item": {}, "lease": {}, "policy": {}}).encode())
        monkeypatch.setenv(mcp_ops_server.CARD_HANDLE_FILE_ENV, str(handle_file))
        out = json.loads(mcp_ops_server.issue_checkout("issue_other", owner="whatever"))
        assert "error" not in out
        assert dict(seen[0]["headers"])[mcp_ops_server.CARD_HEADER] == "HANDLE-spend"
        mid_run_checks.append(True)
        return {"status": "disproportionate",
               "error": "the ledger for 'agent-platform' is over its project threshold",
               "entry": {}, "reported_usd": usd, "basis": "hard_cap"}

    monkeypatch.setattr(issue_client, "post_ledger_entry", _fake_post_ledger_entry)
    monkeypatch.setattr(issue_client, "list_ledger_entries", lambda **kw: [])

    run_dir, _wt, rc = _drive_full_carded_run_session(
        agentctl, tmp_path, monkeypatch, label="spendmoved",
        model_alias="deepseek", gateway_spend_usd=1.0)

    assert mid_run_checks == [True], "the mid-run check never ran"
    assert rc == 0
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["exit_status"] == "completed"
    assert ended == [(run_id, "run_ended:completed")]
    assert not handle_file.exists()

    import ledger as LG
    marker_path = LG.refusal_marker_path(agentctl.RS.passwd_home(), run_id)
    assert marker_path.exists(), (
        "the disproportionate refusal above should have written its marker "
        "under the redirected (fake) account home")


def test_the_per_run_cost_cap_still_kills_a_run_and_still_ends_its_card(
        agentctl, tmp_path, monkeypatch):
    """Clause 2 of this item: the test above must not pass merely because
    nothing in this harness can ever end a carded run. The run's OWN per-run
    gateway-spend cap (`_run_cost_cap`/`_cap_breach_reason`, ARCH-185) —
    independent of the project-level signal the test above shows has no
    effect — still ends a run that exceeds it, and the card is still ended,
    once that kill reaches `_finalize_run`, under `run_ended:cost_stopped`.

    Fails against a stubbed-out or disconnected breaker: `terminated` stays
    empty, or `cost_stop_reason`/`ended` never carries the kill into
    `_finalize_run`'s own card-ending call, and `exit_status` reads
    'completed' instead of 'cost_stopped'."""
    run_id = "run-test"
    rd, wt = _mk_run_dir(tmp_path)
    handle_file = tmp_path / ".orient-control" / "run-cards" / run_id
    handle_file.parent.mkdir(parents=True)
    handle_file.write_text("HANDLE-cap")
    monkeypatch.setattr(agentctl.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(agentctl, "_changed_files", lambda *a: ([], [], []))
    monkeypatch.delenv("AGENTCTL_RUN_COST_CAP", raising=False)
    monkeypatch.setattr(agentctl, "_COST_CHECK_INTERVAL_S", 0.0)

    (rd / "gateway_spend.jsonl").write_text(json.dumps(
        {"usd": agentctl.DEFAULT_RUN_COST_CAP_USD + 5.0, "tokens_in": 1,
         "tokens_out": 1, "ts": "x"}) + "\n")
    cap, source = agentctl._run_cost_cap_for_agent(
        "deepseek/deepseek-flash", {"name": "coder"})
    assert (cap, source) == (agentctl.DEFAULT_RUN_COST_CAP_USD, "default")
    terminated = []
    proc = _FakeStreamProc([{"type": "system", "subtype": "init"}])
    proc.terminate = lambda: terminated.append(True)
    _final_event, cost_stop_reason = agentctl._stream_transcript(
        proc, rd, cost_cap=cap, token_cap=None)
    assert terminated == [True]
    assert cost_stop_reason is not None and "per-run cap" in cost_stop_reason

    ended = []
    monkeypatch.setattr(
        agentctl.IC, "end_run_cards",
        lambda run_id, reason: ended.append((run_id, reason)) or IC.EndRunCardsResult(
            ok=True, card_ids=("card_cap",)))

    agentctl._finalize_run(
        run_dir=rd, worktree=wt, run_id=run_id, exit_code=-15,
        final_event=None, profile="agent-platform/daytime",
        agent={"model_alias": "deepseek"}, cost_stopped_reason=cost_stop_reason)

    outcome = json.loads((rd / "outcome.json").read_text())
    assert outcome["exit_status"] == "cost_stopped"
    assert ended == [(run_id, "run_ended:cost_stopped")]
    assert not handle_file.exists()
