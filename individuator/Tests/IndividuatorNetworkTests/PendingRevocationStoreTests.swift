import Foundation
import Testing
@testable import IndividuatorDaemonCore
@testable import IndividuatorNetwork

/// `PendingRevocationStore` (issue_01M7M3FSQ7GA3GQV6RCM864FRC): the
/// daemon's own durable memory of a card revocation `end_run_cards`
/// dropped locally without the Library's confirmation. A scripted
/// `LibraryCardTransport` stands in for the Library here, the same idiom
/// `CardOperationsRegisterRequestHandlerTests`'s own `RecordingCardTransport`
/// uses — never a real network call.
@Suite struct PendingRevocationStoreTests {
    private final class ScriptedCardTransport: LibraryCardTransport {
        private(set) var revokeCalls: [(cardID: String, reason: String)] = []
        private var revokeScript: [LibraryRevokeOutcome]
        init(revokeScript: [LibraryRevokeOutcome]) { self.revokeScript = revokeScript }
        func served() -> Bool { true }
        func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome {
            .transportError(detail: "redeem should never be called from this file's tests")
        }
        func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome {
            revokeCalls.append((cardID, reason))
            guard !revokeScript.isEmpty else { return .revoked }
            return revokeScript.removeFirst()
        }
    }

    /// A scripted transport whose `revoke` blocks (on an `NSCondition`,
    /// never a `sleep`-based guess) until the test calls `release()` —
    /// used only by the one test here that needs to observe a sweep
    /// actually in progress, never by the script-driven tests above, which
    /// need no concurrency at all.
    private final class GatedCardTransport: LibraryCardTransport {
        private let condition = NSCondition()
        private var released = false
        private let lock = NSLock()
        private(set) var revokeCalls: [(cardID: String, reason: String)] = []
        func served() -> Bool { true }
        func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome {
            .transportError(detail: "redeem should never be called from this file's tests")
        }
        func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome {
            lock.lock(); revokeCalls.append((cardID, reason)); lock.unlock()
            condition.lock()
            while !released { condition.wait() }
            condition.unlock()
            return .revoked
        }
        func release() {
            condition.lock()
            released = true
            condition.broadcast()
            condition.unlock()
        }
        var callCount: Int { lock.lock(); defer { lock.unlock() }; return revokeCalls.count }
    }

    /// Polls `condition` every 5ms until it is `true` or `timeout` elapses
    /// — never a blind `sleep`, so a regression that never satisfies it
    /// fails this assertion instead of hanging the suite forever.
    private func waitUntil(timeout: TimeInterval, _ condition: () -> Bool) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return true }
            Thread.sleep(forTimeInterval: 0.005)
        }
        return condition()
    }

    private func makeDirectory() -> URL {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try! FileManager.default.createDirectory(
            at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        return dir
    }

    @Test func recordWritesTheCardIDAndReasonWithNoSecretAnywhereInTheFile() throws {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())

        store.record(cardID: "card-pending-1", reason: "library_unreachable")

        let entries = store.all()
        #expect(entries.count == 1)
        #expect(entries[0].cardID == "card-pending-1")
        #expect(entries[0].reason == "library_unreachable")

        let fileURL = dir.appendingPathComponent("pending-revocations.json")
        var fileStat = stat()
        #expect(stat(fileURL.path, &fileStat) == 0)
        #expect(fileStat.st_mode & 0o777 == 0o600)
        let onDisk = String(decoding: try Data(contentsOf: fileURL), as: UTF8.self)
        #expect(!onDisk.contains("card.sec"), "the file must never carry a card secret")
    }

    @Test func retryAllRemovesAnEntryTheTransportNowConfirmsRevoked() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(cardID: "card-now-revocable", reason: "library_unreachable")
        let transport = ScriptedCardTransport(revokeScript: [.revoked])

        store.retryAll(transport: transport)

        #expect(store.all().isEmpty)
        #expect(transport.revokeCalls.map(\.cardID) == ["card-now-revocable"])
    }

    @Test func retryAllLeavesAnEntryPendingWhenTheTransportStillRefuses() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(cardID: "card-still-down", reason: "library_unreachable")
        let transport = ScriptedCardTransport(revokeScript: [.transportError(detail: "still down")])

        store.retryAll(transport: transport)

        #expect(store.all().map(\.cardID) == ["card-still-down"])
    }

    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC's own named case: a 404 answer is
    /// `LibraryCardClient.parseRevokeResponse`'s own translation to
    /// `.revoked` (see `LibraryCardClientTests.
    /// revokeTreatsA404AsConfirmedRevocation`) — at this layer, past that
    /// translation, it is indistinguishable from any other confirmation.
    @Test func retryAllClearsAnEntryOnWhatA404AnswerTranslatesToAsRevoked() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(cardID: "card-already-gone", reason: "library_unreachable")
        let transport = ScriptedCardTransport(revokeScript: [.revoked])

        store.retryAll(transport: transport)

        #expect(store.all().isEmpty)
    }

    /// "A new daemon instance over the same pending file, with a reachable
    /// scripted Library, revokes the id at start-up and empties the file."
    @Test func aFreshStoreInstanceOverTheSameFileRetriesAndEmptiesIt() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let beforeRestart = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        beforeRestart.record(cardID: "card-survives-a-restart", reason: "library_unreachable")

        let afterRestart = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        #expect(afterRestart.all().map(\.cardID) == ["card-survives-a-restart"])

        let transport = ScriptedCardTransport(revokeScript: [.revoked])
        afterRestart.retryAll(transport: transport)

        #expect(afterRestart.all().isEmpty)
        #expect(transport.revokeCalls.map(\.cardID) == ["card-survives-a-restart"])
    }

    @Test func recordingPastTheBoundDropsTheOldestEntryAndLogsItsCardID() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        var loggedLines: [String] = []
        let store = PendingRevocationStore(
            directory: dir, requiredOwnerUID: getuid(), logSink: { loggedLines.append($0) })

        for i in 0..<(PendingRevocationStore.maxEntries + 1) {
            store.record(cardID: "card-\(i)", reason: "library_unreachable")
        }

        let entries = store.all()
        #expect(entries.count == PendingRevocationStore.maxEntries)
        #expect(!entries.contains { $0.cardID == "card-0" }, "the oldest entry must be the one dropped")
        #expect(entries.contains { $0.cardID == "card-1" })
        #expect(loggedLines.contains { $0.contains("card-0") })
    }

    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC: the Library's row for a retried
    /// revocation must read differently from a first-try one, so the
    /// reason sent on retry carries a `retry:` prefix ahead of the
    /// original reason.
    @Test func retryAllSendsTheOriginalReasonPrefixedWithRetry() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(cardID: "card-retry-reason", reason: "library_unreachable")
        let transport = ScriptedCardTransport(revokeScript: [.revoked])

        store.retryAll(transport: transport)

        #expect(transport.revokeCalls.map(\.reason) == ["retry:library_unreachable"])
    }

    /// The revoke route's own cap (library-protocol contract §2.6:
    /// "`reason` is at most 200 characters") applies after the `retry:`
    /// prefix is added, not just to the stored reason.
    @Test func retryAllTruncatesTheRetryReasonToTwoHundredCharactersIncludingThePrefix() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        let originalReason = String(repeating: "r", count: 200)
        store.record(cardID: "card-long-reason", reason: originalReason)
        let transport = ScriptedCardTransport(revokeScript: [.revoked])

        store.retryAll(transport: transport)

        let sentReason = transport.revokeCalls.map(\.reason).first
        #expect(sentReason?.count == 200)
        #expect(sentReason == String("retry:\(originalReason)".prefix(200)))
    }

    /// A second retry of an entry still pending after its first retry
    /// sends `retry:<original reason>` again, never `retry:retry:...` —
    /// the stored entry's own `reason` is never rewritten to include the
    /// prefix.
    @Test func aSecondRetryDoesNotDoublePrefixTheReason() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(cardID: "card-retried-twice", reason: "library_unreachable")
        let stillDown = ScriptedCardTransport(revokeScript: [.transportError(detail: "still down")])

        store.retryAll(transport: stillDown)

        let confirmedOnSecondTry = ScriptedCardTransport(revokeScript: [.revoked])
        store.retryAll(transport: confirmedOnSecondTry)

        #expect(stillDown.revokeCalls.map(\.reason) == ["retry:library_unreachable"])
        #expect(confirmedOnSecondTry.revokeCalls.map(\.reason) == ["retry:library_unreachable"])
    }

    /// issue_01M7NZWR2ECB12B8N18FQY5WQR: a retry sends `retry:` + the
    /// entry's own `reason` — the caller's revoke reason — never
    /// `lastError`, a previous attempt's transport failure.
    @Test func retryAllSendsTheCallersReasonNeverTheStoredLastError() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(
            cardID: "card-with-distinct-fields", reason: "run_ended:0",
            lastError: "NIOConnectionError: Connection refused")
        let transport = ScriptedCardTransport(revokeScript: [.revoked])

        store.retryAll(transport: transport)

        #expect(transport.revokeCalls.map(\.reason) == ["retry:run_ended:0"])
    }

    /// issue_01M7NZWR2ECB12B8N18FQY5WQR: a failed retry updates only
    /// `lastError` — `reason`, `recordedAt` and the card id stay exactly as
    /// they were.
    @Test func aFailedRetryUpdatesOnlyLastError() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        let recordedAt = Date(timeIntervalSince1970: 1_700_000_000)
        store.record(
            cardID: "card-retry-fails-again", reason: "run_ended:0", lastError: "first failure",
            now: recordedAt)
        let transport = ScriptedCardTransport(revokeScript: [.transportError(detail: "still down, second time")])

        store.retryAll(transport: transport)

        let entries = store.all()
        #expect(entries.count == 1)
        #expect(entries[0].cardID == "card-retry-fails-again")
        #expect(entries[0].reason == "run_ended:0")
        #expect(entries[0].lastError == "still down, second time")
        #expect(entries[0].recordedAt == recordedAt)
    }

    /// issue_01M7NZWR2ECB12B8N18FQY5WQR: `lastError` is bounded to 300
    /// characters, the same posture `reason` already holds at 200.
    @Test func recordTruncatesLastErrorToThreeHundredCharacters() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        let longError = String(repeating: "e", count: 400)

        store.record(cardID: "card-long-error", reason: "run_ended:0", lastError: longError)

        #expect(store.all()[0].lastError.count == 300)
        #expect(store.all()[0].lastError == String(longError.prefix(300)))
    }

    /// issue_01M7NZWR2ECB12B8N18FQY5WQR: a pending file written before this
    /// fix has no `last_error` key. Such an entry loads with it empty,
    /// keeps its stored `reason` (the true caller reason cannot be
    /// recovered from a file already in that shape), and still retries.
    @Test func aPendingFileWithNoLastErrorKeyLoadsAndRetriesWithItsStoredReason() throws {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let fileURL = dir.appendingPathComponent("pending-revocations.json")
        let oldShapeJSON = """
            [{"card_id": "card-from-before-the-fix", \
            "reason": "NIOConnectionError: Connection refused", \
            "recorded_at": "2026-11-18T00:00:00Z"}]
            """
        try oldShapeJSON.write(to: fileURL, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: fileURL.path)
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())

        let entries = store.all()
        #expect(entries.count == 1)
        #expect(entries[0].reason == "NIOConnectionError: Connection refused")
        #expect(entries[0].lastError == "")

        let transport = ScriptedCardTransport(revokeScript: [.revoked])
        store.retryAll(transport: transport)

        #expect(transport.revokeCalls.map(\.reason) == ["retry:NIOConnectionError: Connection refused"])
        #expect(store.all().isEmpty)
    }

    /// issue_01M7M3FSQ7GA3GQV6RCM864FRC: a Library that is down must cost
    /// one sweep one timeout, not one per pending entry — the first
    /// `.transportError` stops the whole sweep, leaving every entry after
    /// it untouched (and still pending).
    @Test func aSweepAgainstATransportThatTimesOutAttemptsOnlyOneEntryNotAll() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(cardID: "card-1", reason: "library_unreachable")
        store.record(cardID: "card-2", reason: "library_unreachable")
        store.record(cardID: "card-3", reason: "library_unreachable")
        let transport = ScriptedCardTransport(revokeScript: [.transportError(detail: "down")])

        store.retryAll(transport: transport)

        #expect(transport.revokeCalls.count == 1)
        #expect(store.all().map(\.cardID) == ["card-1", "card-2", "card-3"])
    }

    /// A sweep attempts at most `maxEntriesPerSweep` entries even when the
    /// transport confirms every one of them, and a later sweep picks up
    /// where the first left off.
    @Test func aSweepAgainstAConfirmingTransportAttemptsAtMostThePerSweepCapAndTheNextSweepContinues() {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        let total = PendingRevocationStore.maxEntriesPerSweep + 3
        for i in 0..<total {
            store.record(cardID: "card-\(i)", reason: "library_unreachable")
        }
        let transport = ScriptedCardTransport(revokeScript: [])

        store.retryAll(transport: transport)
        #expect(transport.revokeCalls.count == PendingRevocationStore.maxEntriesPerSweep)
        #expect(store.all().count == total - PendingRevocationStore.maxEntriesPerSweep)

        store.retryAll(transport: transport)
        #expect(transport.revokeCalls.count == total)
        #expect(store.all().isEmpty)
    }

    /// `record` (called from `handleEndRunCards`'s own socket thread) must
    /// never wait on a sweep (`PendingRevocationRetryScheduler`'s own
    /// thread) that is blocked inside `transport.revoke` — the lock this
    /// store uses to serialize its file is never held across that call.
    /// Both the entry `record` adds while the sweep is blocked, and the
    /// entry the sweep goes on to remove once released, survive in the
    /// file.
    @Test func recordingANewFailureWhileASweepIsBlockedInRevokeCompletesWithoutWaitingAndBothSurviveInTheFile() throws {
        let dir = makeDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = PendingRevocationStore(directory: dir, requiredOwnerUID: getuid())
        store.record(cardID: "card-already-pending", reason: "library_unreachable")
        let transport = GatedCardTransport()

        let sweepThread = Thread { store.retryAll(transport: transport) }
        sweepThread.start()
        #expect(waitUntil(timeout: 2.0) { transport.callCount == 1 }, "the sweep never reached transport.revoke")

        let start = Date()
        store.record(cardID: "card-recorded-during-sweep", reason: "library_unreachable")
        let elapsed = Date().timeIntervalSince(start)
        #expect(elapsed < 0.5, "record() waited on the sweep's in-flight revoke() call")

        transport.release()
        #expect(waitUntil(timeout: 2.0) { store.all().map(\.cardID) == ["card-recorded-during-sweep"] })
        #expect(transport.revokeCalls.map(\.cardID) == ["card-already-pending"])
    }
}
