import Foundation
import IndividuatorNetwork
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// Handles exactly one already-accepted connection to the root daemon's
/// Unix socket (CQ·447 slice 3). The socket offers exactly two operations —
/// `register` and `authorize` (E12·2 slice S3) — and this type's `switch`
/// on the request's `op` field has exactly those two cases; there is no
/// third operation here, and in particular none that signs caller-supplied
/// bytes.
///
/// `account` is resolved per connection from the peer's uid, as reported by
/// `PeerUIDGate` (never read from the request body, and never fixed once at
/// daemon startup — E12·2: a second account registering is a second
/// connection with a different peer uid, not a different daemon), per 0092
/// decision #2: "the operator account the Individuator observed as its
/// local peer" is the Individuator's own assertion, not something a caller
/// supplies.
///
/// `authorize` RELAYS THE BOSUN'S DECISION; IT DOES NOT ENFORCE ANYTHING OF
/// ITS OWN. Per platform/decisions/0057, stage one is a policy and audit
/// layer, not containment or isolation — this handler adds no boundary
/// beyond the handle lookup below. The Bosun's own tool surface for agents
/// is E12·7's concern, not this one's (CQ·365).
public struct RegisterRequestHandler {
    public let admittedAccounts: [uid_t: String]
    public let transport: RegistrationTransport
    /// Where `authorize` relays a looked-up handle's call (E12·2 slice S3).
    public let authorizationTransport: AuthorizationTransport
    /// Where a successful registration's Bosun session token is parked
    /// (E12·2 slice S2): `handle` stores it here and returns only the
    /// handle this generates, never the token itself. Shared across every
    /// connection this daemon serves — `RegisterSocketServer` hands every
    /// accepted connection to the same `RegisterRequestHandler`, and
    /// `SessionTable` is its own thread-safe type for exactly that reason.
    public let sessions: SessionTable
    /// The peer uid's entity, read from the root-owned account map
    /// (library-protocol contract §2.7: "the Individuator sends `entity`
    /// at redemption from this map, never from the peer"). A uid absent
    /// here, or present with no admitted entry at all, redeems with no
    /// `entity`. Defaults to empty so every existing caller that builds a
    /// `RegisterRequestHandler` for `register`/`authorize` alone — none of
    /// which exercises a card operation — keeps compiling unchanged.
    public let admittedEntities: [uid_t: String]
    /// Where `card_status`/`redeem_card`/`end_run_cards` relay to the
    /// Library (E15·2 slice S3, platform/specs/library-card-client-plan
    /// PR 2). `nil` on a daemon built with no card support at all — every
    /// one of the three operations then answers as if no redeemer were
    /// installed, never by crashing or hanging.
    public let cardTransport: LibraryCardTransport?
    /// The daemon's own memory of a card `end_run_cards` could not confirm
    /// revoked (issue_01M7M3FSQ7GA3GQV6RCM864FRC) — `nil` on a daemon
    /// built with no card support at all, the same reason `cardTransport`
    /// is optional, since nothing records a failure that can never happen
    /// without one.
    public let pendingRevocations: PendingRevocationStore?
    /// Where `end_run_cards` asks for a retry sweep of `pendingRevocations`
    /// (issue_01M7M3FSQ7GA3GQV6RCM864FRC) — `nil` on a daemon built with no
    /// card support at all, the same reason `pendingRevocations` is
    /// optional. `handleEndRunCards` only ever calls `signalSweep()` here;
    /// the sweep itself runs on `PendingRevocationRetryScheduler`'s own
    /// thread, never on this socket's accept loop, so this call never
    /// extends this request's own reply time.
    public let pendingRevocationScheduler: PendingRevocationRetryScheduler?
    /// Where a redeemed card's secret is parked, the same reason `sessions`
    /// exists for the Bosun's own session token: `redeem_card` stores an
    /// entry here and returns only the handle `CardTable.register` mints.
    public let cards: CardTable
    /// Where this handler logs a card operation's own refusal detail — the
    /// production occurrence of 2026-11-11T00:41Z (a `redeem_card` refused
    /// `library_malformed_response` with nothing logged, so diagnosing it
    /// needed the Library's own records) is why `handleRedeemCard` writes
    /// one line here on `.malformedResponse`. Defaults to `print`, the same
    /// stdout the daemon's other startup/forwarding lines already use
    /// (`individuator-daemon/main.swift`'s own `setvbuf`/`print` lines); a
    /// test substitutes a recording closure, the same seam
    /// `ForwardingConnectionHandler.logSink` already uses. Never carries a
    /// response body, `card_secret` or `slip_id` — only the operation name
    /// and the outcome's own `detail` string.
    public let logSink: (String) -> Void
    /// Resolves the connecting peer's admitted uid for `fileDescriptor`,
    /// throwing when it is not one of `admittedAccounts`'s keys. Defaults
    /// to the real `PeerUIDGate.check`; a test overrides this with a
    /// synthetic uid it could not otherwise produce without a real
    /// privilege change — the same idiom `KeyFileStoreTests` uses for an
    /// owner mismatch — so two admitted accounts can be exercised over one
    /// real (same-uid) test connection.
    private let peerUIDCheck: (Int32, Set<uid_t>) throws -> uid_t

    public init(
        admittedAccounts: [uid_t: String], transport: RegistrationTransport,
        authorizationTransport: AuthorizationTransport, sessions: SessionTable,
        admittedEntities: [uid_t: String] = [:], cardTransport: LibraryCardTransport? = nil,
        pendingRevocations: PendingRevocationStore? = nil,
        pendingRevocationScheduler: PendingRevocationRetryScheduler? = nil,
        cards: CardTable = CardTable(), logSink: @escaping (String) -> Void = { print($0) },
        peerUIDCheck: @escaping (Int32, Set<uid_t>) throws -> uid_t = PeerUIDGate.check
    ) {
        self.admittedAccounts = admittedAccounts
        self.transport = transport
        self.authorizationTransport = authorizationTransport
        self.sessions = sessions
        self.admittedEntities = admittedEntities
        self.cardTransport = cardTransport
        self.pendingRevocations = pendingRevocations
        self.pendingRevocationScheduler = pendingRevocationScheduler
        self.cards = cards
        self.logSink = logSink
        self.peerUIDCheck = peerUIDCheck
    }

    /// Checks the peer's uid first (`PeerUIDGate`) — before a single byte
    /// of the request is read — then parses and dispatches the one of the
    /// two requests this socket accepts, retrying `register` once on
    /// `session_machine_mismatch` (`RegistrationReattempt`), and writes one
    /// JSON response line back. Always closes `fileDescriptor` on return.
    public func handle(fileDescriptor: Int32) {
        defer { close(fileDescriptor) }
        SocketIO.setNoSIGPIPE(fileDescriptor: fileDescriptor)

        let account: String
        let peerUID: uid_t
        do {
            peerUID = try peerUIDCheck(fileDescriptor, Set(admittedAccounts.keys))
            account = admittedAccounts[peerUID]!
        } catch {
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "refused": "peer_uid_not_admitted"])
            return
        }

        guard let line = SocketIO.readLineBounded(fileDescriptor: fileDescriptor),
              let requestData = line.data(using: .utf8),
              let request = try? JSONSerialization.jsonObject(with: requestData) as? [String: Any],
              let op = request["op"] as? String
        else {
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "refused": "malformed_request"])
            return
        }

        switch op {
        case "register":
            handleRegister(fileDescriptor: fileDescriptor, request: request, peerUID: peerUID, account: account)
        case "authorize":
            handleAuthorize(fileDescriptor: fileDescriptor, request: request, peerUID: peerUID)
        case "card_status":
            handleCardStatus(fileDescriptor: fileDescriptor, peerUID: peerUID)
        case "redeem_card":
            handleRedeemCard(fileDescriptor: fileDescriptor, request: request, peerUID: peerUID)
        case "end_run_cards":
            handleEndRunCards(fileDescriptor: fileDescriptor, request: request, peerUID: peerUID)
        default:
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "refused": "unknown_operation"])
        }
    }

    private func handleRegister(fileDescriptor: Int32, request: [String: Any], peerUID: uid_t, account: String) {
        guard let callerKind = request["caller_kind"] as? String,
              let ceiling = request["ceiling"] as? String,
              let protocolVersion = request["protocol_version"] as? String
        else {
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "refused": "malformed_request"])
            return
        }

        let outcome = RegistrationReattempt.register(
            transport: transport, account: account, callerKind: callerKind, ceiling: ceiling,
            protocolVersion: protocolVersion)
        let response = registerResponseBody(for: outcome, callerKind: callerKind, peerUID: peerUID, account: account)
        SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: response)
    }

    /// Looks `handle` up in `sessions` for `peerUID` BEFORE any network call
    /// — an unknown handle or one registered under a different uid is
    /// refused right here, the same refusal `SessionTable.lookup` already
    /// names, and `authorizationTransport.authorize` is never called for
    /// either case (E12·2 slice S3). Only once the lookup succeeds does the
    /// looked-up `bosunSessionToken` go out to the Bosun — never into this
    /// function's own response, an error message, or anywhere else.
    private func handleAuthorize(fileDescriptor: Int32, request: [String: Any], peerUID: uid_t) {
        guard let handle = request["handle"] as? String,
              let toolName = request["tool_name"] as? String
        else {
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "refused": "malformed_request"])
            return
        }
        let input = (request["input"] as? [String: Any]) ?? [:]

        switch sessions.lookup(handle: handle, peerUID: peerUID) {
        case .failure(.unknownHandle):
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "refused": "unknown_handle"])
        case .failure(.uidMismatch):
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "refused": "uid_mismatch"])
        case .success(let entry):
            let decision = authorizationTransport.authorize(
                sessionToken: entry.bosunSessionToken, toolName: toolName, input: input)
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: authorizeResponseBody(for: decision))
        }
    }

    /// Builds the one JSON line `handleRegister` writes back. On
    /// `.registered`, stores the Bosun session token in `sessions` and
    /// replies with the handle `SessionTable.register` mints — never
    /// `sessionToken` itself, and nowhere in any other case does a value
    /// derived from it appear: every other outcome case already carried no
    /// token before this change and still does not.
    private func registerResponseBody(
        for outcome: RegistrationOutcome, callerKind: String, peerUID: uid_t, account: String
    ) -> [String: Any] {
        switch outcome {
        case .registered(let sessionID, let sessionToken):
            let handle = sessions.register(
                bosunSessionToken: sessionToken, callerKind: callerKind, registeringUID: peerUID,
                account: account)
            return ["ok": true, "session_id": sessionID, "handle": handle]
        case .refused(let reason, let detail):
            return ["ok": false, "refused": reason, "detail": detail]
        case .serverCertificateRefused(let reason):
            return ["ok": false, "refused": "bosun_server_certificate_refused", "detail": ["reason": reason.description]]
        case .transportError(let detail):
            return ["ok": false, "refused": "transport_error", "detail": ["detail": detail]]
        }
    }

    /// Builds the one JSON line `handleAuthorize` writes back for a decision
    /// that reached `authorizationTransport` (a lookup refusal never calls
    /// this). Carries `allow` and `reason` straight through from the Bosun
    /// — or from `AuthorizationDecision.bosunUnreachable` when the relay
    /// itself could not reach it — without ever losing the reason, plus the
    /// scoped authorization, when there is one, for the caller to inspect.
    private func authorizeResponseBody(for decision: AuthorizationDecision) -> [String: Any] {
        var body: [String: Any] = ["ok": true, "allow": decision.allow, "reason": decision.reason]
        switch decision.authorization {
        case .object(let objectRef):
            body["authorization"] = ["kind": "object", "object_ref": objectRef]
        case .boundary(let toolName):
            body["authorization"] = ["kind": "boundary", "tool_name": toolName]
        case nil:
            break
        }
        return body
    }

    /// Answers whether this machine currently serves library cards — never
    /// a network call, just whether a redeemer credential is readable
    /// (`LibraryCardTransport.served()`'s own doc comment). A daemon built
    /// with no `cardTransport` at all answers `false`, the same answer a
    /// missing redeemer gives.
    ///
    /// `entity` (E15·2 PR 5, platform/specs/library-card-client-plan) is
    /// `admittedEntities[peerUID]` — THIS CONNECTION'S OWN peer uid, never
    /// anything read from the request body, the identical rule
    /// `handleRedeemCard` already follows for the same map one call over.
    /// `nil` when the map carries no entry for this uid (an unadmitted
    /// entity, or a daemon with no entities configured at all), which
    /// `NSNull()` renders as a JSON `null` rather than dropping the key.
    private func handleCardStatus(fileDescriptor: Int32, peerUID: uid_t) {
        let served = cardTransport?.served() ?? false
        let entity = admittedEntities[peerUID]
        SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: [
            "served": served, "entity": (entity as Any?) ?? NSNull(),
        ])
    }

    /// Redeems one call slip (E15·2 slice S3). `entity` is read from
    /// `admittedEntities` for THIS connection's own peer uid — never from
    /// `request` — per library-protocol contract §2.7: "the Individuator
    /// sends `entity` at redemption from this map, never from the peer".
    /// Exactly one redemption attempt reaches `cardTransport.redeem`; there
    /// is no retry here, which is what makes "reports `entity_mismatch`
    /// once and never retries" true without this function doing anything
    /// special for that one reason.
    private func handleRedeemCard(fileDescriptor: Int32, request: [String: Any], peerUID: uid_t) {
        guard let slipID = request["slip_id"] as? String, !slipID.isEmpty,
              let runID = request["run_id"] as? String, !runID.isEmpty
        else {
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": "malformed_request"])
            return
        }
        guard let cardTransport else {
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": "cards_not_served"])
            return
        }
        let entity = admittedEntities[peerUID]

        switch cardTransport.redeem(slipID: slipID, entity: entity) {
        case .issued(let cardSecret, let cardID, let protocolVersion, _, let grant):
            let handle = cards.register(
                cardSecret: cardSecret, cardID: cardID, protocolVersion: protocolVersion, runID: runID,
                registeringUID: peerUID)
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: [
                "ok": true, "handle": handle, "card_id": cardID, "protocol_version": protocolVersion, "grant": grant,
            ])
        case .entityMissingInCard(let cardID):
            // library-protocol contract §2.7's 2026-11-09 revision: "A card
            // refused locally for a missing `entity` is revoked at the
            // Library before the daemon answers `refused`, so no live card
            // is left that nobody holds." Best-effort, like every other
            // revocation this daemon makes: the local refusal below is
            // unconditional, whether or not this revoke call itself
            // succeeds.
            _ = cardTransport.revoke(cardID: cardID, reason: "entity_missing_in_card")
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": "entity_missing_in_card"])
        case .refused(let reason):
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": reason])
        case .malformedResponse(let detail, let cardID):
            // The production occurrence of 2026-11-11T00:41Z: this case
            // used to drop `detail` entirely, so diagnosing a malformed
            // answer needed the Library's own records. Logged here, never
            // with the response body, `card_secret` or `slip_id`.
            logSink("op=redeem_card result=malformed_response detail=\(detail)")
            // library-protocol contract §2.7's 2026-11-09 revision, the same
            // reason `.entityMissingInCard` below revokes best-effort: a
            // 200 answer that issued a card but failed another check must
            // not leave that card live with nobody holding it.
            // card_01M740T6DAZKJ90KPQMAFCVVXN was orphaned this way.
            if let cardID, !cardID.isEmpty {
                _ = cardTransport.revoke(cardID: cardID, reason: "malformed_response")
            }
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": "library_malformed_response"])
        case .serverCertificateRefused:
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": "library_server_certificate_refused"])
        case .transportError:
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": "library_unreachable"])
        }
    }

    /// Ends every card `run_id` holds THAT `peerUID` ITSELF REGISTERED
    /// (E15·2 slice S3). The register socket admits more than one uid, and a
    /// `run_id` is not a secret — it lands in `meta.json`, in a directory
    /// name, in a log line — so the connecting peer's own uid, never the
    /// request body, is what this bounds the operation to: the same check
    /// `handleAuthorize` already makes against `sessions.lookup`'s
    /// `peerUID`, now made against `CardTable.removeEntries`'s `callerUID`.
    /// A card another uid registered under the same `run_id` is left in the
    /// table and never revoked by this call. Each of `peerUID`'s own
    /// matching cards is DROPPED FROM `CardTable` regardless of whether its
    /// own revocation succeeded (platform/specs/library-card-client-plan PR
    /// 2: "revokes each of that run's cards and drops the secrets, even if
    /// a revocation fails") — this function's own caller treats the whole
    /// operation as best-effort, so a card this daemon can no longer prove
    /// revoked at the Library must still stop being presentable from here.
    ///
    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC: dropping the secret on a failed
    /// revocation is unconditional, as above, but the failure itself is no
    /// longer silent. The reply answers `card_ids` (confirmed revoked) and
    /// `revoke_failed` (dropped locally, not confirmed) separately, and
    /// every `revoke_failed` id is recorded in `pendingRevocations` — the
    /// caller's own `reason` kept as the entry's `reason`, the revoke
    /// attempt's failure as its `lastError` (issue_01M7NZWR2ECB12B8N18FQY5WQR:
    /// the two used to share one field, so a retry's transport error
    /// overwrote the caller's own reason) — for a later sweep —
    /// `pendingRevocationScheduler`'s own thread, signaled at the end of
    /// this call, or the daemon's next start-up — to confirm.
    private func handleEndRunCards(fileDescriptor: Int32, request: [String: Any], peerUID: uid_t) {
        guard let runID = request["run_id"] as? String, !runID.isEmpty,
              let reason = request["reason"] as? String, !reason.isEmpty
        else {
            SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["ok": false, "reason": "malformed_request"])
            return
        }
        // The wire's own cap on this field (library-protocol contract
        // §2.6's revoke route: "`reason` is at most 200 characters"),
        // enforced here defensively — the harness's own
        // `individuator_client.end_run_cards` already truncates before
        // sending, but this socket is reachable by any admitted uid, not
        // only through that one caller.
        let truncatedReason = String(reason.prefix(200))

        let removed = cards.removeEntries(forRunID: runID, callerUID: peerUID)
        var cardIDs: [String] = []
        var revokeFailed: [String] = []
        for entry in removed {
            guard let cardTransport else {
                cardIDs.append(entry.cardID)
                continue
            }
            let outcome = cardTransport.revoke(cardID: entry.cardID, reason: truncatedReason)
            if case .revoked = outcome {
                cardIDs.append(entry.cardID)
            } else {
                revokeFailed.append(entry.cardID)
                pendingRevocations?.record(
                    cardID: entry.cardID, reason: truncatedReason, lastError: Self.pendingReason(for: outcome))
            }
        }
        // Only a signal, never an inline retry (issue_01M7M3FSQ7GA3GQV6RCM864FRC:
        // "must not block or fail the current end_run_cards beyond the
        // existing deadline") — the sweep this wakes runs on
        // `PendingRevocationRetryScheduler`'s own thread, never this
        // socket's accept loop, so this call never extends this request's
        // own reply time, regardless of how large the pending backlog is.
        pendingRevocationScheduler?.signalSweep()
        SocketIO.writeJSONLine(fileDescriptor: fileDescriptor, object: ["card_ids": cardIDs, "revoke_failed": revokeFailed])
    }

    /// The text `handleEndRunCards` records as `lastError` in
    /// `pendingRevocations` for a revoke call that did not confirm — never
    /// the card's own secret, which no `LibraryRevokeOutcome` case carries
    /// in the first place.
    private static func pendingReason(for outcome: LibraryRevokeOutcome) -> String {
        switch outcome {
        case .revoked:
            return ""
        case .refused(let reason):
            return reason
        case .malformedResponse(let detail):
            return detail
        case .serverCertificateRefused(let reason):
            return "server_certificate_refused: \(reason)"
        case .transportError(let detail):
            return detail
        }
    }
}
