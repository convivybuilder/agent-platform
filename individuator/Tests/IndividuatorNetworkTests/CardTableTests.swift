import Testing
@testable import IndividuatorDaemonCore
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// `CardTable` (E15·2 slice S3): the in-memory handle-to-card map
/// `redeem_card`/`end_run_cards` share, the same role `SessionTable` plays
/// for the Bosun's own session token.
@Suite struct CardTableTests {
    @Test func twoRedemptionsGetDistinctHandles() {
        let table = CardTable()
        let first = table.register(
            cardSecret: "card.secret-1", cardID: "card-1", protocolVersion: 1, runID: "run-a",
            registeringUID: getuid())
        let second = table.register(
            cardSecret: "card.secret-2", cardID: "card-2", protocolVersion: 1, runID: "run-a",
            registeringUID: getuid())
        #expect(first != second)
    }

    /// The build plan's own named property: "ending one run's cards leaves
    /// another's".
    @Test func endingOneRunsCardsLeavesAnothers() {
        let table = CardTable()
        table.register(
            cardSecret: "card.secret-a1", cardID: "card-a1", protocolVersion: 1, runID: "run-a",
            registeringUID: getuid())
        table.register(
            cardSecret: "card.secret-a2", cardID: "card-a2", protocolVersion: 1, runID: "run-a",
            registeringUID: getuid())
        table.register(
            cardSecret: "card.secret-b1", cardID: "card-b1", protocolVersion: 1, runID: "run-b",
            registeringUID: getuid())

        let removedForA = table.removeEntries(forRunID: "run-a", callerUID: getuid())
        #expect(Set(removedForA.map(\.cardID)) == Set(["card-a1", "card-a2"]))

        let removedForB = table.removeEntries(forRunID: "run-b", callerUID: getuid())
        #expect(removedForB.map(\.cardID) == ["card-b1"])
    }

    @Test func endingARunWithNoCardsReturnsAnEmptyList() {
        let table = CardTable()
        #expect(table.removeEntries(forRunID: "no-such-run", callerUID: getuid()).isEmpty)
    }

    /// Once removed, a run's cards are gone — a second `end_run_cards`
    /// for the same run finds nothing left to revoke.
    @Test func removingARunsCardsTwiceReturnsNothingTheSecondTime() {
        let table = CardTable()
        table.register(
            cardSecret: "card.secret-a1", cardID: "card-a1", protocolVersion: 1, runID: "run-a",
            registeringUID: getuid())

        let first = table.removeEntries(forRunID: "run-a", callerUID: getuid())
        #expect(first.count == 1)
        let second = table.removeEntries(forRunID: "run-a", callerUID: getuid())
        #expect(second.isEmpty)
    }

    /// Two uids each hold a card under the SAME run id: a run id is not
    /// scoped to one uid, so `removeEntries` must still tell the two
    /// entries apart by `registeringUID` alone. Ending the run for the
    /// first uid leaves the second uid's own entry under that same run id
    /// untouched.
    @Test func sameRunIDTwoUIDsEndingForOneUIDLeavesTheOthers() {
        let table = CardTable()
        let uidOne: uid_t = 31337
        let uidTwo: uid_t = 31338
        table.register(
            cardSecret: "card.secret-one", cardID: "card-one", protocolVersion: 1, runID: "run-shared",
            registeringUID: uidOne)
        table.register(
            cardSecret: "card.secret-two", cardID: "card-two", protocolVersion: 1, runID: "run-shared",
            registeringUID: uidTwo)

        let removedForOne = table.removeEntries(forRunID: "run-shared", callerUID: uidOne)
        #expect(removedForOne.map(\.cardID) == ["card-one"])

        // uid two's own entry under the same run id is still in the table.
        let removedForTwo = table.removeEntries(forRunID: "run-shared", callerUID: uidTwo)
        #expect(removedForTwo.map(\.cardID) == ["card-two"])
    }

    // MARK: - lookup (E15·2 slice S4: the forwarding socket's own use)

    @Test func lookupResolvesTheRegisteringUIDsOwnHandle() {
        let table = CardTable()
        let handle = table.register(
            cardSecret: "card.secret-a1", cardID: "card-a1", protocolVersion: 1, runID: "run-a",
            registeringUID: getuid())

        let resolved = table.lookup(handle: handle, peerUID: getuid())
        #expect(resolved == .success(
            CardEntry(
                cardSecret: "card.secret-a1", cardID: "card-a1", protocolVersion: 1, runID: "run-a",
                registeringUID: getuid())))
    }

    @Test func lookupRefusesAnUnknownHandle() {
        let table = CardTable()
        #expect(table.lookup(handle: "bm90LWEtcmVhbC1oYW5kbGU=", peerUID: getuid()) == .failure(.unknownHandle))
    }

    /// A handle registered for one uid is refused for another, with
    /// `.uidMismatch` rather than `.unknownHandle` — this is `end_run_cards`'
    /// own `removeEntries(callerUID:)` check, made here for `lookup`
    /// instead.
    @Test func lookupRefusesAHandleRegisteredForAnotherUID() {
        let table = CardTable()
        let uidOne: uid_t = 31337
        let uidTwo: uid_t = 31338
        let handle = table.register(
            cardSecret: "card.secret-one", cardID: "card-one", protocolVersion: 1, runID: "run-shared",
            registeringUID: uidOne)

        #expect(table.lookup(handle: handle, peerUID: uidTwo) == .failure(.uidMismatch))
        #expect(table.lookup(handle: handle, peerUID: uidOne).map(\.cardID) == .success("card-one"))
    }
}
