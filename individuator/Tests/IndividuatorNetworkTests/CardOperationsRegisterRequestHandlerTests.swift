import Foundation
import Testing
@testable import IndividuatorDaemonCore
@testable import IndividuatorNetwork
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

private func makeSocketPair() -> (Int32, Int32) {
    var fds: [Int32] = [0, 0]
    let result = fds.withUnsafeMutableBufferPointer { socketpair(AF_UNIX, SOCK_STREAM, 0, $0.baseAddress) }
    precondition(result == 0, "socketpair() failed")
    SocketIO.setNoSIGPIPE(fileDescriptor: fds[0])
    SocketIO.setNoSIGPIPE(fileDescriptor: fds[1])
    return (fds[0], fds[1])
}

/// Polls `condition` every 5ms until it is `true` or `timeout` elapses —
/// never a blind `sleep`, so a regression that never satisfies it fails
/// this assertion instead of hanging the suite forever.
private func waitUntil(timeout: TimeInterval, _ condition: () -> Bool) -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if condition() { return true }
        Thread.sleep(forTimeInterval: 0.005)
    }
    return condition()
}

private struct NeverCalledRegistrationTransport: RegistrationTransport {
    func register(account: String, callerKind: String, ceiling: String, protocolVersion: String) -> RegistrationOutcome {
        Issue.record("register should never be called from this file's card-only tests")
        return .transportError(detail: "unexpected call")
    }
}

private struct NeverCalledAuthorizationTransport: AuthorizationTransport {
    func authorize(sessionToken: String, toolName: String, input: [String: Any]) -> AuthorizationDecision {
        Issue.record("authorize should never be called from this file's card-only tests")
        return .bosunUnreachable
    }
}

/// A scripted `LibraryCardTransport`: records every call it was made with
/// (and, for `redeem`, the `entity` it was actually passed) and answers
/// from a fixed script, one outcome per call in order — never raises, the
/// same discipline every other scripted transport in this package follows.
private final class RecordingCardTransport: LibraryCardTransport {
    private(set) var servedAnswer: Bool
    private(set) var redeemCalls: [(slipID: String, entity: String?)] = []
    private(set) var revokeCalls: [(cardID: String, reason: String)] = []
    private var redeemScript: [LibraryRedeemOutcome]
    private var revokeScript: [LibraryRevokeOutcome]

    init(servedAnswer: Bool = true, redeemScript: [LibraryRedeemOutcome] = [], revokeScript: [LibraryRevokeOutcome] = []) {
        self.servedAnswer = servedAnswer
        self.redeemScript = redeemScript
        self.revokeScript = revokeScript
    }

    func served() -> Bool { servedAnswer }

    func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome {
        redeemCalls.append((slipID, entity))
        guard !redeemScript.isEmpty else {
            Issue.record("redeem called with no scripted outcome left")
            return .transportError(detail: "no script")
        }
        return redeemScript.removeFirst()
    }

    func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome {
        revokeCalls.append((cardID, reason))
        guard !revokeScript.isEmpty else { return .revoked }
        return revokeScript.removeFirst()
    }
}

/// A `LibraryCardTransport` whose `revoke` blocks, on an `NSCondition`
/// (never a `sleep`-based guess), for exactly the card ids named in
/// `blockedCardIDs` — the Library-outage scenario this file's
/// `PendingRevocationRetryScheduler`-wired tests exercise, where the
/// BACKLOG's revoke calls are the ones stuck on an unreachable Library
/// while a handler's own, unrelated card still confirms normally. Blocked
/// calls stay blocked until `release()`.
private final class SelectivelyBlockingCardTransport: LibraryCardTransport {
    private let condition = NSCondition()
    private var released = false
    private let lock = NSLock()
    private let blockedCardIDs: Set<String>
    private(set) var revokeCalls: [(cardID: String, reason: String)] = []

    init(blockedCardIDs: Set<String>) { self.blockedCardIDs = blockedCardIDs }

    func served() -> Bool { true }
    func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome {
        .transportError(detail: "redeem should never be called from this file's tests")
    }

    func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome {
        lock.lock(); revokeCalls.append((cardID, reason)); lock.unlock()
        guard blockedCardIDs.contains(cardID) else { return .revoked }
        condition.lock()
        while !released { condition.wait() }
        condition.unlock()
        return .transportError(detail: "simulated library outage")
    }

    func release() {
        condition.lock()
        released = true
        condition.broadcast()
        condition.unlock()
    }

    func callCount(for cardID: String) -> Int {
        lock.lock(); defer { lock.unlock() }
        return revokeCalls.filter { $0.cardID == cardID }.count
    }
}

/// The root daemon's Unix socket's `card_status`/`redeem_card`/`end_run_cards`
/// operations (E15·2 slice S3, platform/specs/library-card-client-plan
/// PR 2; library-protocol contract §2.7). Drives `RegisterRequestHandler`
/// directly over a real connected socket pair, the same idiom
/// `RegisterRequestHandlerTests` uses for `register`/`authorize` — a
/// scripted `LibraryCardTransport` stands in for the Library here, so none
/// of this touches a real network.
@Suite struct CardOperationsRegisterRequestHandlerTests {
    private func sendAndReceive(_ fd: Int32, request: [String: Any]) -> [String: Any]? {
        var line = try! JSONSerialization.data(withJSONObject: request)
        line.append(UInt8(ascii: "\n"))
        line.withUnsafeBytes { ptr in _ = write(fd, ptr.baseAddress, ptr.count) }

        var responseBytes: [UInt8] = []
        var byte: UInt8 = 0
        while true {
            let n = read(fd, &byte, 1)
            if n <= 0 || byte == UInt8(ascii: "\n") { break }
            responseBytes.append(byte)
        }
        return try? JSONSerialization.jsonObject(with: Data(responseBytes)) as? [String: Any]
    }

    private func sendRaw(handler: RegisterRequestHandler, request: [String: Any]) -> [UInt8] {
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        var line = try! JSONSerialization.data(withJSONObject: request)
        line.append(UInt8(ascii: "\n"))
        line.withUnsafeBytes { ptr in _ = write(clientFD, ptr.baseAddress, ptr.count) }
        var responseBytes: [UInt8] = []
        var byte: UInt8 = 0
        while true {
            let n = read(clientFD, &byte, 1)
            if n <= 0 || byte == UInt8(ascii: "\n") { break }
            responseBytes.append(byte)
        }
        close(clientFD)
        return responseBytes
    }

    private func makeHandler(
        cardTransport: LibraryCardTransport?, admittedEntities: [uid_t: String] = [:], cards: CardTable = CardTable()
    ) -> RegisterRequestHandler {
        RegisterRequestHandler(
            admittedAccounts: [getuid(): "operator"], transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            admittedEntities: admittedEntities, cardTransport: cardTransport, cards: cards)
    }

    /// Builds a handler that resolves the connecting peer as `uid`
    /// regardless of this process's real uid — the same `peerUIDCheck`
    /// override idiom `RegisterRequestHandlerTests.
    /// twoAdmittedUIDsRegisterSessionsWithDifferingAccounts` uses, so a
    /// second admitted account can be exercised over a real (same-uid)
    /// test connection.
    private func makeHandler(
        forUID uid: uid_t, admittedAccounts: [uid_t: String], admittedEntities: [uid_t: String] = [:],
        cardTransport: LibraryCardTransport?, cards: CardTable
    ) -> RegisterRequestHandler {
        RegisterRequestHandler(
            admittedAccounts: admittedAccounts, transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            admittedEntities: admittedEntities, cardTransport: cardTransport, cards: cards,
            peerUIDCheck: { _, _ in uid })
    }

    // MARK: - card_status

    @Test func cardStatusReportsServedFromTheTransport() {
        let handler = makeHandler(cardTransport: RecordingCardTransport(servedAnswer: true))
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "card_status"])
        close(clientFD)

        #expect(response?["served"] as? Bool == true)
    }

    @Test func cardStatusReportsFalseWithNoCardTransportAtAll() {
        let handler = makeHandler(cardTransport: nil)
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "card_status"])
        close(clientFD)

        #expect(response?["served"] as? Bool == false)
    }

    /// E15·2 PR 5 (platform/specs/library-card-client-plan): `card_status`
    /// answers the CONNECTING PEER's own entity, read from `admittedEntities`
    /// the same way `handleRedeemCard` already does.
    @Test func cardStatusReportsTheConnectingPeersEntity() {
        let handler = makeHandler(
            cardTransport: RecordingCardTransport(servedAnswer: true),
            admittedEntities: [getuid(): "entity-a"])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "card_status"])
        close(clientFD)

        #expect(response?["entity"] as? String == "entity-a")
    }

    @Test func cardStatusReportsNullEntityWithNoMapEntryForThisPeer() {
        let handler = makeHandler(
            cardTransport: RecordingCardTransport(servedAnswer: true), admittedEntities: [:])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "card_status"])
        close(clientFD)

        #expect(response?["entity"] is NSNull)
    }

    /// The daemon never reads an `entity` sent in the REQUEST — only this
    /// connection's own peer uid decides the answer (library-protocol
    /// contract §2.7: "the Individuator sends `entity` at redemption from
    /// this map, never from the peer" — the same rule for `card_status`).
    @Test func cardStatusIgnoresAnyEntityFieldInTheRequest() {
        let handler = makeHandler(
            cardTransport: RecordingCardTransport(servedAnswer: true),
            admittedEntities: [getuid(): "entity-a"])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(
            clientFD, request: ["op": "card_status", "entity": "attacker-supplied"])
        close(clientFD)

        #expect(response?["entity"] as? String == "entity-a")
    }

    /// Two admitted uids, two different entities — pins that the LOOKUP is
    /// keyed on the connecting peer's own uid, not simply "whatever entity
    /// the map carries" (a handler built with only one entry would not
    /// distinguish the two).
    @Test func cardStatusDistinguishesTwoAdmittedPeersEntities() {
        let cards = CardTable()
        let handlerA = makeHandler(
            forUID: 9001, admittedAccounts: [9001: "crew-a", 9002: "crew-b"],
            admittedEntities: [9001: "entity-a", 9002: "entity-b"],
            cardTransport: RecordingCardTransport(servedAnswer: true), cards: cards)
        let handlerB = makeHandler(
            forUID: 9002, admittedAccounts: [9001: "crew-a", 9002: "crew-b"],
            admittedEntities: [9001: "entity-a", 9002: "entity-b"],
            cardTransport: RecordingCardTransport(servedAnswer: true), cards: cards)

        let (serverFDA, clientFDA) = makeSocketPair()
        let threadA = Thread { handlerA.handle(fileDescriptor: serverFDA) }
        threadA.start()
        let responseA = sendAndReceive(clientFDA, request: ["op": "card_status"])
        close(clientFDA)
        #expect(responseA?["entity"] as? String == "entity-a")

        let (serverFDB, clientFDB) = makeSocketPair()
        let threadB = Thread { handlerB.handle(fileDescriptor: serverFDB) }
        threadB.start()
        let responseB = sendAndReceive(clientFDB, request: ["op": "card_status"])
        close(clientFDB)
        #expect(responseB?["entity"] as? String == "entity-b")
    }

    // MARK: - redeem_card

    @Test func redeemCardRefusesAMalformedRequest() {
        let handler = makeHandler(cardTransport: RecordingCardTransport())
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "s1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == false)
        #expect(response?["reason"] as? String == "malformed_request")
    }

    @Test func redeemCardWithNoCardTransportRefusesCardsNotServed() {
        let handler = makeHandler(cardTransport: nil)
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "s1", "run_id": "r1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == false)
        #expect(response?["reason"] as? String == "cards_not_served")
    }

    /// library-protocol contract §2.7: "It sends `entity` from the map
    /// entry for the peer uid, never from the request" — the request here
    /// carries no `entity` field at all (the wire doesn't define one for
    /// `redeem_card`), and the transport still receives the uid's mapped
    /// entity.
    @Test func redeemCardSendsTheEntityFromTheAdmittedEntitiesMapForThePeerUID() {
        let transport = RecordingCardTransport(
            redeemScript: [.issued(cardSecret: "card.sec", cardID: "c1", protocolVersion: 1, entity: "acme", grant: ["k": "v"])])
        let handler = makeHandler(cardTransport: transport, admittedEntities: [getuid(): "acme"])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        close(clientFD)

        #expect(transport.redeemCalls.count == 1)
        #expect(transport.redeemCalls[0].slipID == "slip-1")
        #expect(transport.redeemCalls[0].entity == "acme")
        #expect(response?["ok"] as? Bool == true)
        #expect(response?["handle"] is String)
        #expect(response?["card_id"] as? String == "c1")
        // The production occurrence of 2026-11-11T00:41Z: the harness must
        // receive `protocol_version` as the JSON integer the Library sent,
        // never a string the daemon re-encoded.
        #expect(response?["protocol_version"] as? Int == 1)
        #expect(response?["protocol_version"] as? String == nil)
        #expect((response?["grant"] as? [String: Any])?["k"] as? String == "v")
    }

    @Test func redeemCardWithNoAdmittedEntityForThePeerSendsNoEntity() {
        let transport = RecordingCardTransport(
            redeemScript: [.issued(cardSecret: "card.sec", cardID: "c1", protocolVersion: 1, entity: nil, grant: [:])])
        let handler = makeHandler(cardTransport: transport, admittedEntities: [:])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        _ = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        close(clientFD)

        #expect(transport.redeemCalls[0].entity == nil)
    }

    /// The redeemed card is stored in `CardTable` under the handle this
    /// reply carries, bound to the run id the request named.
    @Test func redeemCardRegistersTheCardUnderTheReturnedHandle() {
        let cards = CardTable()
        let transport = RecordingCardTransport(
            redeemScript: [.issued(cardSecret: "card.sec", cardID: "c1", protocolVersion: 1, entity: nil, grant: [:])])
        let handler = makeHandler(cardTransport: transport, cards: cards)
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-x"])
        close(clientFD)

        guard let handle = response?["handle"] as? String else {
            Issue.record("no handle in reply")
            return
        }
        let removed = cards.removeEntries(forRunID: "run-x", callerUID: getuid())
        #expect(removed.count == 1)
        #expect(removed[0].cardID == "c1")
        #expect(removed[0].cardSecret == "card.sec")
        _ = handle
    }

    /// The production occurrence of 2026-11-11: a card minted from a
    /// fleet-wide credential answers with `entity` present and JSON
    /// `null`, not an absent `entity` key — §2.7's "the card gains
    /// `entity`, `null` when that credential had none" names this a card
    /// with no entity, so the daemon issues it over the socket rather than
    /// refusing and revoking it.
    @Test func redeemCardIssuesWithNoRevokeWhenTheCardAnswersWithANullEntity() {
        let transport = RecordingCardTransport(
            redeemScript: [.issued(cardSecret: "card.sec", cardID: "c-null-entity", protocolVersion: 1, entity: nil, grant: ["k": "v"])])
        let handler = makeHandler(cardTransport: transport, admittedEntities: [getuid(): "acme"])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == true)
        #expect(response?["card_id"] as? String == "c-null-entity")
        #expect(transport.revokeCalls.isEmpty)
    }

    /// §2.7's 2026-11-09 revision: a 200 answer whose card lacks `entity`
    /// when `entity` was sent is refused locally, AND revoked at the
    /// Library before the daemon answers — so no live card is left that
    /// nobody holds.
    @Test func redeemCardRevokesAndRefusesWhenTheCardLacksAnEntityThatWasSent() {
        let transport = RecordingCardTransport(redeemScript: [.entityMissingInCard(cardID: "c-orphan")])
        let handler = makeHandler(cardTransport: transport, admittedEntities: [getuid(): "acme"])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == false)
        #expect(response?["reason"] as? String == "entity_missing_in_card")
        #expect(transport.revokeCalls.count == 1)
        #expect(transport.revokeCalls[0].cardID == "c-orphan")
    }

    /// The Library's own refusal reason (e.g. `entity_mismatch`) is
    /// forwarded verbatim, with no local retry — `handleRedeemCard` calls
    /// the transport exactly once per request.
    @Test func redeemCardForwardsTheLibrarysRefusalReason() {
        let transport = RecordingCardTransport(redeemScript: [.refused(reason: "entity_mismatch")])
        let handler = makeHandler(cardTransport: transport, admittedEntities: [getuid(): "acme"])
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == false)
        #expect(response?["reason"] as? String == "entity_mismatch")
        #expect(transport.redeemCalls.count == 1)
    }

    /// No secret — not the card's own secret, and not the redeemer token,
    /// which this handler never even sees — appears anywhere in the
    /// encoded reply line.
    @Test func redeemCardReplyContainsNoCardSecretAnywhereInItsEncodedBytes() {
        let transport = RecordingCardTransport(
            redeemScript: [.issued(cardSecret: "the-card-secret-value", cardID: "c1", protocolVersion: 1, entity: nil, grant: [:])])
        let handler = makeHandler(cardTransport: transport)

        let responseBytes = sendRaw(
            handler: handler, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        let encoded = String(decoding: responseBytes, as: UTF8.self)

        #expect(!encoded.contains("the-card-secret-value"))
        #expect(encoded.contains("\"ok\""))
    }

    /// The Steward's 2026-11-11 ruling and the occurrence it names
    /// (`card_01M740T6DAZKJ90KPQMAFCVVXN`, orphaned at 00:41Z): a 200
    /// answer that issued a card but failed another check — missing
    /// `card_secret`, or a `protocol_version` that is missing, a string, a
    /// boolean, or non-integral, each distinguished by
    /// `LibraryCardClientTests`'s own parsing tests — still carries a
    /// `card_id` the daemon can revoke, so no live card is left that
    /// nobody holds. Parameterized over the detail text each of those
    /// parse failures produces; the daemon's own revoke-on-malformed
    /// behavior is identical for all of them, since it keys off `cardID`
    /// being present, not off which check failed.
    @Test(arguments: [
        "200 response is missing card_secret",
        "200 response has a missing or non-integer protocol_version",
    ])
    func redeemCardRevokesAndRefusesWhenA200AnswerFailsAnotherCheckButCarriesACardID(detail: String) {
        let transport = RecordingCardTransport(
            redeemScript: [.malformedResponse(detail: detail, cardID: "c-orphaned-by-malformed-response")])
        let handler = makeHandler(cardTransport: transport)
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == false)
        #expect(response?["reason"] as? String == "library_malformed_response")
        #expect(transport.revokeCalls.count == 1)
        #expect(transport.revokeCalls[0].cardID == "c-orphaned-by-malformed-response")
        #expect(transport.revokeCalls[0].reason == "malformed_response")
    }

    /// The companion case: when the malformed answer carries no `card_id`
    /// at all (the field itself is what is missing or unparseable), there
    /// is nothing to revoke, and this handler makes no revoke call.
    @Test func redeemCardMakesNoRevokeCallWhenTheMalformedResponseCarriesNoCardID() {
        let transport = RecordingCardTransport(
            redeemScript: [.malformedResponse(detail: "200 response is missing card_id", cardID: nil)])
        let handler = makeHandler(cardTransport: transport)
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "redeem_card", "slip_id": "slip-1", "run_id": "run-1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == false)
        #expect(response?["reason"] as? String == "library_malformed_response")
        #expect(transport.revokeCalls.isEmpty)
    }

    /// The production occurrence of 2026-11-11T00:41Z logged nothing, so
    /// diagnosing the refusal needed the Library's own records. This
    /// handler now writes one line naming the operation and the outcome's
    /// own `detail` — and never the request's own `slip_id` or any card
    /// secret, neither of which this handler ever passes to `logSink`.
    @Test func redeemCardLogsTheMalformedDetailWithNoSlipIDOrSecret() {
        var loggedLines: [String] = []
        let transport = RecordingCardTransport(
            redeemScript: [.malformedResponse(detail: "200 response is missing card_secret", cardID: "c-logged-1")])
        let handler = RegisterRequestHandler(
            admittedAccounts: [getuid(): "operator"], transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            cardTransport: transport, logSink: { loggedLines.append($0) })
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        _ = sendAndReceive(
            clientFD, request: ["op": "redeem_card", "slip_id": "slip-with-a-secret-looking-value", "run_id": "run-1"])
        close(clientFD)

        #expect(loggedLines.count == 1)
        #expect(loggedLines[0].contains("op=redeem_card"))
        #expect(loggedLines[0].contains("200 response is missing card_secret"))
        #expect(!loggedLines[0].contains("slip-with-a-secret-looking-value"))
    }

    // MARK: - end_run_cards

    @Test func endRunCardsRefusesAMalformedRequest() {
        let handler = makeHandler(cardTransport: RecordingCardTransport())
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(clientFD, request: ["op": "end_run_cards", "run_id": "run-1"])
        close(clientFD)

        #expect(response?["ok"] as? Bool == false)
        #expect(response?["reason"] as? String == "malformed_request")
    }

    /// The build plan's own named property: ending one run's cards leaves
    /// another's.
    @Test func endRunCardsRevokesOnlyTheNamedRunsCardsAndLeavesAnothers() {
        let cards = CardTable()
        cards.register(cardSecret: "card.a1", cardID: "card-a1", protocolVersion: 1, runID: "run-a", registeringUID: getuid())
        cards.register(cardSecret: "card.a2", cardID: "card-a2", protocolVersion: 1, runID: "run-a", registeringUID: getuid())
        cards.register(cardSecret: "card.b1", cardID: "card-b1", protocolVersion: 1, runID: "run-b", registeringUID: getuid())
        let transport = RecordingCardTransport()
        let handler = makeHandler(cardTransport: transport, cards: cards)

        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(
            clientFD, request: ["op": "end_run_cards", "run_id": "run-a", "reason": "run_ended:0"])
        close(clientFD)

        let cardIDs = Set((response?["card_ids"] as? [String]) ?? [])
        #expect(cardIDs == Set(["card-a1", "card-a2"]))
        #expect(Set(transport.revokeCalls.map(\.cardID)) == Set(["card-a1", "card-a2"]))
        #expect(transport.revokeCalls.allSatisfy { $0.reason == "run_ended:0" })

        // run-b's card is untouched: a second call for it still finds it.
        let (serverFD2, clientFD2) = makeSocketPair()
        let thread2 = Thread { handler.handle(fileDescriptor: serverFD2) }
        thread2.start()
        let response2 = sendAndReceive(
            clientFD2, request: ["op": "end_run_cards", "run_id": "run-b", "reason": "run_ended:0"])
        close(clientFD2)
        #expect((response2?["card_ids"] as? [String]) == ["card-b1"])
    }

    /// Even when the upstream revocation itself refuses, the card is still
    /// dropped from the table (platform/specs/library-card-client-plan PR
    /// 2: "drops the secrets, even if a revocation fails") — but
    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC: it is reported under
    /// `revoke_failed`, never under `card_ids`, since the Library has not
    /// confirmed it.
    @Test func endRunCardsDropsTheCardEvenWhenTheUpstreamRevocationFails() {
        let cards = CardTable()
        cards.register(cardSecret: "card.a1", cardID: "card-a1", protocolVersion: 1, runID: "run-a", registeringUID: getuid())
        let transport = RecordingCardTransport(revokeScript: [.transportError(detail: "library unreachable")])
        let handler = makeHandler(cardTransport: transport, cards: cards)

        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(
            clientFD, request: ["op": "end_run_cards", "run_id": "run-a", "reason": "redeem_failed"])
        close(clientFD)

        #expect((response?["card_ids"] as? [String]) == [])
        #expect((response?["revoke_failed"] as? [String]) == ["card-a1"])
        #expect(cards.removeEntries(forRunID: "run-a", callerUID: getuid()).isEmpty)
    }

    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC's own named test: a failed revoke
    /// is recorded in `pendingRevocations` with the card id and a failure
    /// reason, and never with the card's own secret.
    /// issue_01M7NZWR2ECB12B8N18FQY5WQR: the caller's own `reason` and the
    /// transport failure are kept apart — `reason` is what the caller gave
    /// `end_run_cards`, `lastError` is the transport failure's description.
    @Test func endRunCardsRecordsAFailedRevocationInThePendingStoreWithNoSecret() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(
            at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: dir) }
        let pendingRevocations = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        let cards = CardTable()
        cards.register(
            cardSecret: "card.the-card-secret", cardID: "card-a1", protocolVersion: 1, runID: "run-a",
            registeringUID: getuid())
        let transport = RecordingCardTransport(revokeScript: [.refused(reason: "library_refused")])
        let handler = RegisterRequestHandler(
            admittedAccounts: [getuid(): "operator"], transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            cardTransport: transport, pendingRevocations: pendingRevocations, cards: cards)

        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(
            clientFD, request: ["op": "end_run_cards", "run_id": "run-a", "reason": "redeem_failed"])
        close(clientFD)

        #expect((response?["revoke_failed"] as? [String]) == ["card-a1"])
        let pending = pendingRevocations.all()
        #expect(pending.map(\.cardID) == ["card-a1"])
        #expect(pending[0].reason == "redeem_failed")
        #expect(pending[0].lastError == "library_refused")
        let fileURL = dir.appendingPathComponent("pending-revocations.json")
        let onDisk = String(decoding: try Data(contentsOf: fileURL), as: UTF8.self)
        #expect(!onDisk.contains("card.the-card-secret"))
    }

    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC: `end_run_cards` signals a retry
    /// sweep of every pending entry at the end of the call, before it
    /// writes its reply — a card recorded pending by an earlier call is
    /// confirmed and cleared by `pendingRevocationScheduler`'s own thread,
    /// for an unrelated run, once the Library is reachable again. Never
    /// inline: `handleEndRunCards` itself never calls `transport.revoke`
    /// for `card-left-over`, only the scheduler's own background sweep
    /// does, which is why this polls rather than asserting immediately
    /// after the reply.
    @Test func endRunCardsSignalsASweepThatClearsAPendingEntryForAnUnrelatedRun() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(
            at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: dir) }
        let pendingRevocations = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        pendingRevocations.record(cardID: "card-left-over", reason: "library_unreachable")
        let transport = RecordingCardTransport()
        let scheduler = PendingRevocationRetryScheduler(store: pendingRevocations, transport: transport, sweepInterval: 60)
        scheduler.start()
        let handler = RegisterRequestHandler(
            admittedAccounts: [getuid(): "operator"], transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            cardTransport: transport, pendingRevocations: pendingRevocations,
            pendingRevocationScheduler: scheduler, cards: CardTable())

        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        _ = sendAndReceive(
            clientFD, request: ["op": "end_run_cards", "run_id": "an-unrelated-run", "reason": "killed"])
        close(clientFD)

        #expect(waitUntil(timeout: 2.0) { pendingRevocations.all().isEmpty })
        #expect(transport.revokeCalls.map(\.cardID) == ["card-left-over"])
    }

    /// The reviewers' finding on the prior round: the register socket
    /// admits more than one uid, and a run id is not a secret, so
    /// `end_run_cards` must bound itself to the CALLING peer's own cards —
    /// not every card that happens to share the named `run_id`. Two
    /// synthetic uids each hold a card under the SAME run id; ending the
    /// run as the first uid ends only that uid's card, leaves the second
    /// uid's card in the table (unrevoked upstream), and names only the
    /// first uid's card in the reply.
    @Test func endRunCardsFromOneUIDNeverTouchesAnotherUIDsCardUnderTheSameRunID() {
        let admittedAccounts: [uid_t: String] = [41001: "crew-one", 41002: "crew-two"]
        let cards = CardTable()
        cards.register(
            cardSecret: "card.crew-one", cardID: "card-crew-one", protocolVersion: 1, runID: "run-shared",
            registeringUID: 41001)
        cards.register(
            cardSecret: "card.crew-two", cardID: "card-crew-two", protocolVersion: 1, runID: "run-shared",
            registeringUID: 41002)
        let transport = RecordingCardTransport()
        let handler = makeHandler(
            forUID: 41001, admittedAccounts: admittedAccounts, cardTransport: transport, cards: cards)

        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(
            clientFD, request: ["op": "end_run_cards", "run_id": "run-shared", "reason": "run_ended:0"])
        close(clientFD)

        #expect((response?["card_ids"] as? [String]) == ["card-crew-one"])
        #expect(transport.revokeCalls.map(\.cardID) == ["card-crew-one"])

        // crew-two's own card under the same run id is still in the table,
        // and was never sent upstream for revocation.
        let stillHeldForTwo = cards.removeEntries(forRunID: "run-shared", callerUID: 41002)
        #expect(stillHeldForTwo.map(\.cardID) == ["card-crew-two"])
        #expect(transport.revokeCalls.map(\.cardID) == ["card-crew-one"])
    }

    @Test func endRunCardsForARunWithNoCardsAnswersAnEmptyList() {
        let handler = makeHandler(cardTransport: RecordingCardTransport())
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()
        let response = sendAndReceive(
            clientFD, request: ["op": "end_run_cards", "run_id": "no-such-run", "reason": "killed"])
        close(clientFD)

        #expect((response?["card_ids"] as? [String]) == [])
    }

    // MARK: - pending-revocation retry sweeps run off this socket's own thread

    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC's own named defect: with the old
    /// inline `retryAll`, `end_run_cards` would wait out the Library's own
    /// timeout for every pending backlog entry, in addition to its own
    /// card, before replying. With the backlog's own retry blocked on a
    /// `PendingRevocationRetryScheduler` sweep running on its own thread,
    /// `end_run_cards` for an unrelated run returns promptly and still
    /// reports its own (unrelated) card correctly.
    @Test func endRunCardsReturnsPromptlyAndReportsItsOwnCardWhileABacklogSweepIsBlockedInRevoke() {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try! FileManager.default.createDirectory(
            at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: dir) }
        let pendingRevocations = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        pendingRevocations.record(cardID: "card-backlog", reason: "library_unreachable")
        let transport = SelectivelyBlockingCardTransport(blockedCardIDs: ["card-backlog"])
        let scheduler = PendingRevocationRetryScheduler(store: pendingRevocations, transport: transport, sweepInterval: 60)
        scheduler.start()
        scheduler.signalSweep()
        #expect(waitUntil(timeout: 2.0) { transport.callCount(for: "card-backlog") == 1 }, "the sweep never reached transport.revoke")

        let cards = CardTable()
        cards.register(cardSecret: "card.own", cardID: "card-own", protocolVersion: 1, runID: "run-a", registeringUID: getuid())
        let handler = RegisterRequestHandler(
            admittedAccounts: [getuid(): "operator"], transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            cardTransport: transport, pendingRevocations: pendingRevocations,
            pendingRevocationScheduler: scheduler, cards: cards)
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()

        let start = Date()
        let response = sendAndReceive(
            clientFD, request: ["op": "end_run_cards", "run_id": "run-a", "reason": "run_ended:0"])
        let elapsed = Date().timeIntervalSince(start)
        close(clientFD)
        transport.release()

        #expect(elapsed < 1.0, "end_run_cards waited on the blocked backlog sweep")
        #expect((response?["card_ids"] as? [String]) == ["card-own"])
        #expect((response?["revoke_failed"] as? [String]) == [])
    }

    /// The register socket keeps answering `card_status` while a sweep of
    /// the pending-revocation backlog is in flight on
    /// `PendingRevocationRetryScheduler`'s own thread — never the accept
    /// loop this handler is driven from.
    @Test func theRegisterSocketAnswersCardStatusWhileASweepIsInFlight() {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try! FileManager.default.createDirectory(
            at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: dir) }
        let pendingRevocations = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        pendingRevocations.record(cardID: "card-backlog", reason: "library_unreachable")
        let transport = SelectivelyBlockingCardTransport(blockedCardIDs: ["card-backlog"])
        let scheduler = PendingRevocationRetryScheduler(store: pendingRevocations, transport: transport, sweepInterval: 60)
        scheduler.start()
        scheduler.signalSweep()
        #expect(waitUntil(timeout: 2.0) { transport.callCount(for: "card-backlog") == 1 }, "the sweep never reached transport.revoke")

        let handler = RegisterRequestHandler(
            admittedAccounts: [getuid(): "operator"], transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            cardTransport: transport, pendingRevocations: pendingRevocations,
            pendingRevocationScheduler: scheduler, cards: CardTable())
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()

        let start = Date()
        let response = sendAndReceive(clientFD, request: ["op": "card_status"])
        let elapsed = Date().timeIntervalSince(start)
        close(clientFD)
        transport.release()

        #expect(elapsed < 1.0, "card_status waited on the in-flight sweep")
        #expect(response?["served"] as? Bool == true)
    }

    /// `PendingRevocationRetryScheduler.start()` and `signalSweep()` both
    /// return at once — never after a sweep actually runs — so a daemon
    /// start-up that calls them is never delayed before it reaches
    /// `RegisterSocketServer.run()`'s own bind/listen/accept, regardless of
    /// how long the backlog's own sweep blocks. Once that socket would be
    /// serving, a request succeeds while the start-up sweep triggered a
    /// moment earlier is still blocked in `revoke`, not yet finished.
    @Test func theSchedulerStartsAndSignalsPromptlyAndTheSocketServesBeforeTheStartUpSweepFinishes() {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try! FileManager.default.createDirectory(
            at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: dir) }
        let pendingRevocations = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        pendingRevocations.record(cardID: "card-backlog", reason: "library_unreachable")
        let transport = SelectivelyBlockingCardTransport(blockedCardIDs: ["card-backlog"])
        let scheduler = PendingRevocationRetryScheduler(store: pendingRevocations, transport: transport, sweepInterval: 60)

        let start = Date()
        scheduler.start()
        scheduler.signalSweep()
        let startupElapsed = Date().timeIntervalSince(start)
        #expect(startupElapsed < 0.2, "start()/signalSweep() must never block the thread that goes on to bind/listen")

        #expect(waitUntil(timeout: 2.0) { transport.callCount(for: "card-backlog") == 1 }, "the start-up sweep never reached transport.revoke")

        let handler = RegisterRequestHandler(
            admittedAccounts: [getuid(): "operator"], transport: NeverCalledRegistrationTransport(),
            authorizationTransport: NeverCalledAuthorizationTransport(), sessions: SessionTable(),
            cardTransport: transport, pendingRevocations: pendingRevocations,
            pendingRevocationScheduler: scheduler, cards: CardTable())
        let (serverFD, clientFD) = makeSocketPair()
        let thread = Thread { handler.handle(fileDescriptor: serverFD) }
        thread.start()

        let requestStart = Date()
        let response = sendAndReceive(clientFD, request: ["op": "card_status"])
        let requestElapsed = Date().timeIntervalSince(requestStart)
        close(clientFD)
        transport.release()

        #expect(requestElapsed < 1.0, "the socket was not serving while the start-up sweep was still in flight")
        #expect(response?["served"] as? Bool == true)
    }
}
