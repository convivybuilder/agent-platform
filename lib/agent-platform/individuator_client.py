"""Unix-socket client for the root Individuator daemon's register socket
(E12-2 slice S4a, agent-platform/architecture/e12-2-individuator-build-plan
section "S4. Dispatch and co sessions register through the local
Individuator").

Standard library only: this module runs inside `agentctl spawn`'s detached
supervisor, past the double-fork `_detach_and_run` does with a bare
`os.fork()` and no exec in between, where a dependency this process has not
already fully initialized (e.g. an HTTPS stack) is unsafe to touch for the
first time (see `_mint_run_github_token_out_of_process`'s docstring in
`bin/agentctl` for the crash this exact shape caused once already).

Talks only the wire shape `RegisterRequestHandler.swift` actually implements:
one JSON object per line, written to and read from the Unix-domain socket at
`DEFAULT_SOCKET_PATH`. `register` is the only operation this module sends;
`authorize` is a different slice's (S3's) concern and has no caller here.

Every failure this module can observe — the socket file absent, the
connection refused, a connect or read timeout, a reply that is not one
well-formed JSON line, or a reply whose `ok` field is not `true` — comes
back as `RegisterResult(ok=False, reason=...)`, never an exception. The
caller has exactly one thing to do with any refusal reason, which is refuse
the run the same way (`registration_refused`), so there is no case that
needs telling apart by exception type.

The whole exchange (connect, write, every read) is bounded by ONE absolute
deadline, not by re-arming a fixed per-call timeout before each socket
operation: a peer that sends one byte just inside each `settimeout` window
could otherwise hold this call open indefinitely, which is exactly the hang
this module's own fail-closed contract exists to prevent. See `register`
and `_register_over_connected_socket` for where the deadline is set and
recomputed.
"""
from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass

DEFAULT_SOCKET_PATH = "/var/db/individuator-daemon/register.sock"

# Where `bin/install-individuator` (its own `--launch-daemons-dir`, default
# unchanged) copies the daemon's LaunchDaemon plist on a real install, and
# the ONLY path this module treats as "the Individuator is installed" (the
# operator, 2026-11-03: a fresh Builder install, with no daemon, must still
# dispatch).
# `--launch-daemons-dir` is a test seam for the installer; no flag or
# environment variable on the spawn side ever changes this constant — the
# only way a test redirects it is `monkeypatch.setattr(individuator_client,
# "DEFAULT_LAUNCH_DAEMONS_DIR", ...)`, the same seam `DEFAULT_SOCKET_PATH`
# already relies on, which nothing a dispatched run controls can reach.
DEFAULT_LAUNCH_DAEMONS_DIR = "/Library/LaunchDaemons"
INDIVIDUATOR_PLIST_NAME = "com.convivy.individuator.plist"

# Bounded so a hung or malicious peer at the other end of the socket cannot
# make a dispatch wait forever — this is a local control socket restricted
# to a handful of admitted uids (`PeerUIDGate`), not a listener exposed to
# any network, so a few seconds is generous rather than tight.
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 5.0

# Bounds the register reply the same way `SocketIO.readLineBounded` bounds
# the request on the daemon side — a reply that never sends a newline must
# not make this read grow without limit.
_MAX_REPLY_BYTES = 64 * 1024


@dataclass(frozen=True)
class RegisterResult:
    """What `register` returns.

    `ok=True` carries `handle` and `session_id` and nothing else — the exact
    shape `RegisterRequestHandler.registerResponseBody`'s `.registered` case
    writes back (`{"ok": true, "session_id": ..., "handle": ...}`). `ok=False`
    carries a named `reason` and never a handle: every refusal branch below
    returns before a `handle` field is ever read off the wire into this
    struct.

    `skipped` is set only by `_register_agent_session`'s own pre-check
    (never by anything in this module, which only ever talks to a daemon
    that is installed) when `individuator_installed()` is `False`: `ok=True`
    with no `handle`/`session_id`, naming why no daemon was ever dialed —
    the one caller of this field (`_register_agent_session`'s call sites in
    `bin/agentctl`) uses it to record `individuator_registered: false` and
    `individuator_skipped: <skipped>` in `meta.json` instead of a real
    registration.
    """
    ok: bool
    handle: str | None = None
    session_id: str | None = None
    reason: str | None = None
    skipped: str | None = None


def individuator_installed(launch_daemons_dir: str | None = None) -> bool:
    """Whether the Individuator's root daemon is installed on this machine —
    the ONLY thing this checks is the LaunchDaemon plist
    `bin/install-individuator` copies in
    (`<launch_daemons_dir>/INDIVIDUATOR_PLIST_NAME`), never whether the
    daemon is actually running: a down daemon with its plist still in place
    must still refuse registration (`register`'s own
    `individuator_socket_absent`/`individuator_connect_failed` reasons), not
    read as "not installed" and silently skip.

    `launch_daemons_dir` defaults to `None` and is resolved against this
    module's own `DEFAULT_LAUNCH_DAEMONS_DIR` global INSIDE the function
    body, the same reason `register`'s `socket_path` does: a test patches
    `individuator_client.DEFAULT_LAUNCH_DAEMONS_DIR` to redirect every
    caller that passes no explicit override, which is every call
    `bin/agentctl` ever makes.

    macOS-only by construction, not by a platform check: launchd loads a
    system daemon only from `/Library/LaunchDaemons`, and
    `bin/install-individuator` only ever writes a macOS LaunchDaemon plist
    there, so a Linux machine — with no `/Library` at all — reads as not
    installed purely because `os.path.isfile` finds nothing, the same path
    this function would take on a Mac that never ran the installer. That is
    correct today. It stops being correct the day something installs a
    systemd unit instead, at which point THIS function has to grow an
    equivalent check deliberately — it will not happen on its own.
    """
    if launch_daemons_dir is None:
        launch_daemons_dir = DEFAULT_LAUNCH_DAEMONS_DIR
    return os.path.isfile(os.path.join(launch_daemons_dir, INDIVIDUATOR_PLIST_NAME))


def register(*, caller_kind: str, ceiling: str, protocol_version: str = "1",
             socket_path: str | None = None,
             connect_timeout_s: float | None = None,
             read_timeout_s: float | None = None) -> RegisterResult:
    """Register one session with the local Individuator daemon and return
    its reply.

    `ceiling` is the opaque TEXT the daemon stores and the Bosun later
    interprets (`bosun_authz.ceiling_text_from_entries`'s output shape) —
    this module gives it no meaning of its own, the same way the daemon
    does not (platform/decisions/0092 Handoff).

    `socket_path`/`connect_timeout_s`/`read_timeout_s` default to `None` and
    are resolved against this module's own globals INSIDE the function body
    rather than as ordinary default-argument values, so a test (or any other
    caller) can point a call with no explicit override at a fake socket by
    patching `individuator_client.DEFAULT_SOCKET_PATH` — an argument default
    bound at `def` time would freeze the real path into every call made
    before the patch, immune to it afterwards.

    `connect_timeout_s + read_timeout_s` is the ABSOLUTE deadline for the
    whole exchange — connect, write and every read — computed once here and
    threaded through to `_register_over_connected_socket`, which recomputes
    the remaining time before each socket operation rather than re-arming
    either fixed timeout. See the module docstring for why a fixed per-call
    timeout alone does not bound the call.
    """
    if socket_path is None:
        socket_path = DEFAULT_SOCKET_PATH
    if connect_timeout_s is None:
        connect_timeout_s = CONNECT_TIMEOUT_S
    if read_timeout_s is None:
        read_timeout_s = READ_TIMEOUT_S
    deadline = time.monotonic() + connect_timeout_s + read_timeout_s

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return RegisterResult(ok=False, reason="individuator_deadline_exceeded")
        sock.settimeout(remaining)
        try:
            sock.connect(socket_path)
        except FileNotFoundError:
            return RegisterResult(ok=False, reason="individuator_socket_absent")
        except (ConnectionRefusedError, PermissionError, NotADirectoryError,
                socket.timeout, OSError) as exc:
            return RegisterResult(ok=False, reason=f"individuator_connect_failed: {exc}")

        return _register_over_connected_socket(
            sock, caller_kind=caller_kind, ceiling=ceiling,
            protocol_version=protocol_version, read_timeout_s=read_timeout_s,
            deadline=deadline)
    finally:
        sock.close()


def _register_over_connected_socket(sock: socket.socket, *, caller_kind: str, ceiling: str,
                                    protocol_version: str, read_timeout_s: float,
                                    deadline: float | None = None) -> RegisterResult:
    """The wire exchange itself, over a socket `register` has already
    connected — split out so a test can drive it directly over one end of a
    `socket.socketpair()`, the same way `tests/test_bosun_registration.py`
    exercises `RegistrationServer`'s protocol logic without ever calling
    `bind()` (a real listening socket needs a sandbox that allows local
    binding, which this suite must not assume).

    `deadline` is an absolute `time.monotonic()` value covering both the
    write below and every read; `register` passes its own connect+read
    budget through here. `None` (every existing direct caller, including
    this module's own tests) falls back to `time.monotonic() +
    read_timeout_s`, so a caller that only cares about bounding the read
    keeps that one `read_timeout_s` knob. Each socket operation below
    recomputes the time remaining against this one deadline and refuses
    with a named reason, WITHOUT making another socket call, the moment
    that remainder is at or below zero — never `settimeout(0)` (non-blocking)
    and never `settimeout(None)` (blocking) by accident."""
    if deadline is None:
        deadline = time.monotonic() + read_timeout_s
    request = {
        "op": "register",
        "caller_kind": caller_kind,
        "ceiling": ceiling,
        "protocol_version": protocol_version,
    }
    line = (json.dumps(request) + "\n").encode("utf-8")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return RegisterResult(ok=False, reason="individuator_deadline_exceeded")
    try:
        sock.settimeout(remaining)
        sock.sendall(line)
    except (socket.timeout, OSError) as exc:
        return RegisterResult(ok=False, reason=f"individuator_write_failed: {exc}")

    try:
        raw = _read_reply_line(sock, deadline)
    except socket.timeout:
        return RegisterResult(ok=False, reason="individuator_read_timeout")
    except OSError as exc:
        return RegisterResult(ok=False, reason=f"individuator_read_failed: {exc}")

    return _parse_reply(raw)


def _read_reply_line(sock: socket.socket, deadline: float) -> bytes:
    """Read until a `\\n`-terminated line or EOF, bounded by
    `_MAX_REPLY_BYTES` AND by `deadline` (an absolute `time.monotonic()`
    value). Each `recv`'s own timeout is the time remaining before
    `deadline`, recomputed on every iteration — never the fixed
    `read_timeout_s` re-armed each time — so a peer that trickles one byte
    just inside every individual `recv` call still cannot hold this loop
    open past `deadline`. A remaining time at or below zero raises
    `socket.timeout` directly, without calling `recv` again."""
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("individuator reply deadline exceeded")
        sock.settimeout(remaining)
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if b"\n" in chunk:
            break
        if total > _MAX_REPLY_BYTES:
            raise OSError("individuator reply exceeded the maximum reply size")
    return b"".join(chunks).split(b"\n", 1)[0]


def _parse_reply(raw: bytes) -> RegisterResult:
    if not raw:
        return RegisterResult(ok=False, reason="individuator_no_reply")
    try:
        reply = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return RegisterResult(ok=False, reason="individuator_malformed_reply")
    if not isinstance(reply, dict):
        return RegisterResult(ok=False, reason="individuator_malformed_reply")

    if reply.get("ok") is not True:
        reason = reply.get("refused")
        if not isinstance(reason, str) or not reason:
            reason = "individuator_refused"
        return RegisterResult(ok=False, reason=reason)

    handle = reply.get("handle")
    session_id = reply.get("session_id")
    if not isinstance(handle, str) or not handle or not isinstance(session_id, str) or not session_id:
        return RegisterResult(ok=False, reason="individuator_malformed_reply")

    return RegisterResult(ok=True, handle=handle, session_id=session_id)


# ---------------------------------------------------------------------------
# The library-card operations (E15·2 PR 3, platform/specs/library-card-
# client-plan): `card_status`, `redeem_card` and `end_run_cards`, every one
# a second request/reply exchange over this same register socket, in the
# identical one-absolute-deadline, never-raise shape `register` above
# already establishes. None of these three is `register` itself, and none
# of `register`/`_register_over_connected_socket`/`_parse_reply` above is
# touched — see `_register_socket_call` below for the shared wire mechanics
# the three build on instead.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CardStatusResult:
    """What `card_status` returns. `ok=True` carries `served` — whether this
    machine's daemon currently serves library cards (a redeemer credential
    installed, PR 2's `install-individuator --library-redeemer-token-file`)
    — and `entity`, and never a `reason`. `ok=False` means the attempt to
    ask could not complete at all (daemon absent, unreachable, timed out, a
    malformed reply) and carries a named `reason`, never raised.

    `entity` (E15·2 PR 5, platform/specs/library-card-client-plan) is the
    daemon's own account map's entry for the CALLING process's peer uid —
    `None` when that entry carries no entity, when the map has no entry for
    this uid, or when the daemon answered with no `entity` field at all (an
    older daemon, from before this field existed): every one of those reads
    as "nothing to compare", not as a malformed reply."""
    ok: bool
    served: bool | None = None
    entity: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class RedeemCardResult:
    """What `redeem_card` returns. `ok=True` carries `handle` (the opaque
    reference this process may keep — never the card's own secret, which
    stays in the daemon's memory), `card_id`, `protocol_version` and
    `grant`, and never a `reason`. `ok=False` carries a named `reason` —
    either this module's own transport failure, or the daemon's own refusal
    of the redemption itself (an already-redeemed slip, an expired one, the
    Library refusing the daemon's own redeemer) — and never a handle.

    `protocol_version` is an `int` — the Steward's 2026-11-11 ruling on the
    production occurrence of 2026-11-11T00:41Z: "the Library has served an
    integer since redemption existed... the client conforms." The daemon's
    own `redeem_card` reply (`RegisterRequestHandler.handleRedeemCard`)
    sends it as the JSON integer it got from the Library, unchanged."""
    ok: bool
    handle: str | None = None
    card_id: str | None = None
    protocol_version: int | None = None
    grant: dict | None = None
    reason: str | None = None


@dataclass(frozen=True)
class EndRunCardsResult:
    """What `end_run_cards` returns. `ok=True` carries `card_ids` — every
    card this run held that the Library confirmed revoked (an empty tuple
    for a run that held none) — and `revoke_failed`, the cards this call
    dropped locally without that confirmation (the daemon's own pending-
    revocation store retries those, not this process); never a `reason`.
    `ok=False` carries a named `reason` and never either tuple.

    `revoke_failed` reads as an empty tuple for a reply with no
    `revoke_failed` key at all, an older daemon's shape from before this
    field existed, the same forward-compatible reading `CardStatusResult.
    entity` already gives an absent key."""
    ok: bool
    card_ids: tuple[str, ...] | None = None
    revoke_failed: tuple[str, ...] | None = None
    reason: str | None = None


# The wire's own cap on `end_run_cards`'s `reason` field — enforced here,
# client-side, so a caller never has to remember it: every caller in
# `bin/agentctl` (`"redeem_failed"`, `"killed"`, `f"run_ended:{exit_status}"`,
# `"spawn_preflight_failed"`, `"registry_lost"`) is already well inside it,
# and truncating is strictly safer than a daemon-side refusal of an
# otherwise-ordinary revocation.
_END_RUN_CARDS_REASON_MAX_LEN = 200


def _register_socket_call(request: dict, *, socket_path: str | None,
                          connect_timeout_s: float | None,
                          read_timeout_s: float | None) -> "tuple[dict | None, str | None]":
    """The shared wire mechanics `card_status`/`redeem_card`/`end_run_cards`
    each build their own typed result from: connect to the register socket,
    send ONE JSON request line, and read ONE JSON reply line, bounded by one
    absolute deadline covering connect, write and every read — exactly the
    budget `register`/`_register_over_connected_socket` apply to the `op:
    "register"` exchange, recomputed before each socket operation rather
    than a per-call timeout re-armed (see this module's own docstring for
    why a fixed per-call timeout alone does not bound the call).

    Returns `(reply, None)` for a well-formed JSON object reply — whatever
    its own `ok`/`served`/etc. fields say, unexamined here — or `(None,
    reason)` for every failure this module can observe at the TRANSPORT
    level (the three named reasons `register` already uses for the same
    failures, unprefixed by any operation name since they are not specific
    to one). Never raises. The CONNECT step lives here; the send/read
    exchange itself is `_exchange_register_socket_request`, split out below
    for the identical testing reason `register`'s own split into `register`
    + `_register_over_connected_socket` already states — a test drives it
    directly over one end of a `socket.socketpair()`, never a bound/
    listening socket (this sandbox refuses `bind()` on a Unix-domain path;
    see this module's test file)."""
    path = DEFAULT_SOCKET_PATH if socket_path is None else socket_path
    connect_s = CONNECT_TIMEOUT_S if connect_timeout_s is None else connect_timeout_s
    read_s = READ_TIMEOUT_S if read_timeout_s is None else read_timeout_s
    deadline = time.monotonic() + connect_s + read_s

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "individuator_deadline_exceeded"
        sock.settimeout(remaining)
        try:
            sock.connect(path)
        except FileNotFoundError:
            return None, "individuator_socket_absent"
        except (ConnectionRefusedError, PermissionError, NotADirectoryError,
                socket.timeout, OSError) as exc:
            return None, f"individuator_connect_failed: {exc}"
        return _exchange_register_socket_request(sock, request, deadline)
    finally:
        sock.close()


def _exchange_register_socket_request(sock: socket.socket, request: dict,
                                      deadline: float) -> "tuple[dict | None, str | None]":
    """The send/read half of `_register_socket_call`, over a socket already
    connected — split out so a test can drive it directly over one end of a
    `socket.socketpair()`, the same reason `register`'s own
    `_register_over_connected_socket` exists (see that function's own
    docstring)."""
    line = (json.dumps(request) + "\n").encode("utf-8")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, "individuator_deadline_exceeded"
    try:
        sock.settimeout(remaining)
        sock.sendall(line)
    except (socket.timeout, OSError) as exc:
        return None, f"individuator_write_failed: {exc}"

    try:
        raw = _read_reply_line(sock, deadline)
    except socket.timeout:
        return None, "individuator_read_timeout"
    except OSError as exc:
        return None, f"individuator_read_failed: {exc}"

    if not raw:
        return None, "individuator_no_reply"
    try:
        reply = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, "individuator_malformed_reply"
    if not isinstance(reply, dict):
        return None, "individuator_malformed_reply"
    return reply, None


def card_status(*, socket_path: str | None = None,
                connect_timeout_s: float | None = None,
                read_timeout_s: float | None = None) -> CardStatusResult:
    """Ask the local daemon whether it currently serves library cards (PR 2's
    `card_status` operation) — a redeemer credential installed and a table
    to hold cards in, neither of which this module assumes without asking.
    Also carries the daemon's own `entity` answer (PR 5) for this process's
    own peer uid — a reply with no `entity` key at all (an older daemon)
    reads the same as one answering `null`, both `CardStatusResult.entity
    is None`. `socket_path`/`connect_timeout_s`/`read_timeout_s` have the
    identical `None`-resolved-inside-the-body shape `register` documents,
    for the identical reason (a test patches this module's own globals)."""
    reply, reason = _register_socket_call(
        {"op": "card_status"}, socket_path=socket_path,
        connect_timeout_s=connect_timeout_s, read_timeout_s=read_timeout_s)
    if reply is None:
        return CardStatusResult(ok=False, reason=reason)
    served = reply.get("served")
    if not isinstance(served, bool):
        return CardStatusResult(ok=False, reason="individuator_malformed_reply")
    entity = reply.get("entity")
    if entity is not None and not isinstance(entity, str):
        return CardStatusResult(ok=False, reason="individuator_malformed_reply")
    return CardStatusResult(ok=True, served=served, entity=entity)


def redeem_card(slip_id: str, run_id: str, *, socket_path: str | None = None,
                connect_timeout_s: float | None = None,
                read_timeout_s: float | None = None) -> RedeemCardResult:
    """Redeem one call slip through the local daemon (PR 2's `redeem_card`
    operation): the daemon — the only process holding the Library's
    redeemer credential — presents `slip_id` at `POST /tokens/redeem` under
    ITS OWN identity and returns the card's opaque handle, never the card's
    secret, which stays in the daemon's own memory. `run_id` ties the
    resulting card to the run that redeemed it, for `end_run_cards` to find
    later and for the daemon's own forwarding handler to check the peer uid
    against."""
    reply, reason = _register_socket_call(
        {"op": "redeem_card", "slip_id": slip_id, "run_id": run_id},
        socket_path=socket_path, connect_timeout_s=connect_timeout_s,
        read_timeout_s=read_timeout_s)
    if reply is None:
        return RedeemCardResult(ok=False, reason=reason)
    if reply.get("ok") is not True:
        refused = reply.get("reason")
        if not isinstance(refused, str) or not refused:
            refused = "individuator_refused"
        return RedeemCardResult(ok=False, reason=refused)
    handle = reply.get("handle")
    card_id = reply.get("card_id")
    protocol_version = reply.get("protocol_version")
    # `bool` is a subclass of `int` in Python, so `isinstance(True, int)` is
    # `True` — excluded explicitly, the same reason
    # `LibraryCardClient.parseProtocolVersion` (Swift) checks for
    # `CFBoolean` before reading a numeric value off an `NSNumber`.
    if (not isinstance(handle, str) or not handle
            or not isinstance(card_id, str) or not card_id
            or not isinstance(protocol_version, int) or isinstance(protocol_version, bool)):
        return RedeemCardResult(ok=False, reason="individuator_malformed_reply")
    grant = reply.get("grant")
    if not isinstance(grant, dict):
        return RedeemCardResult(ok=False, reason="individuator_malformed_reply")
    return RedeemCardResult(ok=True, handle=handle, card_id=card_id,
                            protocol_version=protocol_version, grant=grant)


def end_run_cards(run_id: str, reason: str, *, socket_path: str | None = None,
                  connect_timeout_s: float | None = None,
                  read_timeout_s: float | None = None) -> EndRunCardsResult:
    """Revoke every card `run_id` holds (PR 2's `end_run_cards` operation),
    with `reason` recorded against each — truncated to
    `_END_RUN_CARDS_REASON_MAX_LEN` characters before it ever reaches the
    wire, the wire's own cap on the field. Best-effort by contract (every
    caller in `bin/agentctl` treats a failure here as "nothing to clean up
    further", never as a reason to stop finalizing or killing a run) but
    this function itself still never raises, same as every other one here —
    the caller's own best-effort posture is layered on top of this, not a
    substitute for it."""
    reply, failure = _register_socket_call(
        {"op": "end_run_cards", "run_id": run_id,
         "reason": reason[:_END_RUN_CARDS_REASON_MAX_LEN]},
        socket_path=socket_path, connect_timeout_s=connect_timeout_s,
        read_timeout_s=read_timeout_s)
    if reply is None:
        return EndRunCardsResult(ok=False, reason=failure)
    card_ids = reply.get("card_ids")
    if not isinstance(card_ids, list) or not all(isinstance(c, str) for c in card_ids):
        return EndRunCardsResult(ok=False, reason="individuator_malformed_reply")
    revoke_failed = reply.get("revoke_failed", [])
    if not isinstance(revoke_failed, list) or not all(isinstance(c, str) for c in revoke_failed):
        return EndRunCardsResult(ok=False, reason="individuator_malformed_reply")
    return EndRunCardsResult(ok=True, card_ids=tuple(card_ids), revoke_failed=tuple(revoke_failed))
