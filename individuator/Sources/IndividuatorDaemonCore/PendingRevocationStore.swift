import Foundation
import IndividuatorCore
import IndividuatorNetwork
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// One card `end_run_cards` dropped locally without the Library's
/// confirmation (issue_01M7M3FSQ7GA3GQV6RCM864FRC): its `cardID`, the
/// `reason` the caller gave `end_run_cards` for ending the run (never the
/// card's own secret, which this type never sees), `lastError` — the most
/// recent transport failure's own description, never sent to the Library
/// (issue_01M7NZWR2ECB12B8N18FQY5WQR: the two used to share one field, so a
/// retry's `NIOConnectionError` overwrote the caller's own
/// `run_ended:<exit_status>`/`killed`/`redeem_failed`) — and the time it
/// was recorded.
public struct PendingRevocationEntry: Equatable {
    public let cardID: String
    public let reason: String
    public let lastError: String
    public let recordedAt: Date

    public init(cardID: String, reason: String, lastError: String = "", recordedAt: Date) {
        self.cardID = cardID
        self.reason = reason
        self.lastError = lastError
        self.recordedAt = recordedAt
    }
}

/// The root daemon's durable memory of a card revocation it could not
/// confirm (issue_01M7M3FSQ7GA3GQV6RCM864FRC): on 2026-11-15 two runs
/// finalized while the Library was unreachable, `end_run_cards` dropped
/// each card's secret as the plan always intended, and the daemon reported
/// both as ended with nothing left anywhere to retry them — this type is
/// the retry's own memory, surviving the daemon restart that empties
/// `CardTable`.
///
/// One JSON array, at `directory`/`IndividuatorPaths.
/// pendingRevocationsFileName`, written through a `KeyFileStore` — the
/// same root-owned, 0600 custody `redeemerTokenStore` and the machine key
/// already use, one directory over. Never holds a card's secret, only its
/// id, a failure reason and a timestamp.
///
/// Every public method is best-effort and never throws: a read of a
/// missing, unreadable or malformed file reads as empty, and a write that
/// fails is logged and dropped, the same posture `RegisterRequestHandler`
/// already holds every card operation to (platform/specs/library-card-
/// client-plan PR 2: "even if a revocation fails"). A caller never has to
/// guard a call to this type with its own try/catch.
public final class PendingRevocationStore {
    /// The bound on how many entries this file ever holds
    /// (issue_01M7M3FSQ7GA3GQV6RCM864FRC: "a long outage cannot grow it
    /// without limit"). Recording past this drops the single oldest entry
    /// — the one first appended — and logs the card id it dropped, never
    /// silently.
    public static let maxEntries = 1000

    /// The bound on how many entries one `retryAll` sweep attempts
    /// (issue_01M7M3FSQ7GA3GQV6RCM864FRC: a Library that is down costs one
    /// timeout per sweep, not one per pending entry — see this type's own
    /// `PendingRevocationRetryScheduler`, which is what now calls this
    /// repeatedly rather than once per `end_run_cards`).
    public static let maxEntriesPerSweep = 10

    private let keyFileStore: KeyFileStore
    private let lock = NSLock()
    private let logSink: (String) -> Void

    public init(
        directory: URL, requiredOwnerUID: uid_t = 0, logSink: @escaping (String) -> Void = { print($0) }
    ) {
        self.keyFileStore = KeyFileStore(
            directory: directory, fileName: IndividuatorPaths.pendingRevocationsFileName,
            requiredOwnerUID: requiredOwnerUID)
        self.logSink = logSink
    }

    /// Records `cardID` as pending, replacing any earlier entry for the
    /// same id (a card retried and failed again gets today's reason and
    /// today's time, not yesterday's). `lastError` is truncated to 300
    /// characters and never sent to the Library. Drops the single oldest
    /// entry, with one `logSink` line naming its card id, when this would
    /// otherwise exceed `maxEntries`.
    public func record(cardID: String, reason: String, lastError: String = "", now: Date = Date()) {
        lock.lock()
        defer { lock.unlock() }
        var entries = loadLocked()
        entries.removeAll { $0.cardID == cardID }
        entries.append(
            PendingRevocationEntry(
                cardID: cardID, reason: reason, lastError: String(lastError.prefix(300)), recordedAt: now))
        if entries.count > Self.maxEntries {
            let dropped = entries.removeFirst()
            logSink("op=pending_revocation result=dropped_oldest card_id=\(dropped.cardID)")
        }
        writeLocked(entries)
    }

    /// Updates only `lastError` for `cardID`'s entry — `reason`,
    /// `recordedAt` and the card id itself stay exactly as they were
    /// (issue_01M7NZWR2ECB12B8N18FQY5WQR: a failed retry must not lose the
    /// caller's own reason). A no-op if no entry exists for that id.
    /// Truncated to 300 characters, like `record`'s own `lastError`.
    private func updateLastError(cardID: String, lastError: String) {
        lock.lock()
        defer { lock.unlock() }
        var entries = loadLocked()
        guard let index = entries.firstIndex(where: { $0.cardID == cardID }) else { return }
        let existing = entries[index]
        entries[index] = PendingRevocationEntry(
            cardID: existing.cardID, reason: existing.reason, lastError: String(lastError.prefix(300)),
            recordedAt: existing.recordedAt)
        writeLocked(entries)
    }

    /// Every entry currently pending, oldest first.
    public func all() -> [PendingRevocationEntry] {
        lock.lock()
        defer { lock.unlock() }
        return loadLocked()
    }

    /// Retries at most `maxEntriesPerSweep` pending entries' revoke against
    /// `transport`, removing each one the Library now confirms (`.revoked`
    /// — `LibraryCardClient.parseRevokeResponse`'s own doc comment: a 200
    /// `revoked: true` or a 404 both count), and stops the whole sweep at
    /// the first `.transportError` — a timeout or a refused connection,
    /// never a definite answer from the Library — so a Library that is
    /// down costs this call one timeout, not one per pending entry
    /// (issue_01M7M3FSQ7GA3GQV6RCM864FRC). A `.refused`,
    /// `.malformedResponse` or `.serverCertificateRefused` answer is a
    /// definite answer too (the Library was reached), so that entry stays
    /// pending and the sweep moves on to the next one. Best-effort for the
    /// whole call: never throws, and never extends any deadline a caller
    /// already has — this is why `RegisterRequestHandler.handleEndRunCards`
    /// no longer calls this inline; see `PendingRevocationRetryScheduler`,
    /// which now calls this repeatedly, on its own thread, instead.
    ///
    /// Sends `retry:<entry.reason>`, truncated to the revoke route's own
    /// 200-character cap (library-protocol contract §2.6) after the prefix
    /// is added, so the Library's row for a retried revocation reads
    /// differently from a first-try one. The stored entry keeps its
    /// original `reason`, so a second retry sends `retry:<original>`
    /// again, never `retry:retry:...`.
    public func retryAll(transport: LibraryCardTransport) {
        for entry in all().prefix(Self.maxEntriesPerSweep) {
            let retryReason = String("retry:\(entry.reason)".prefix(200))
            switch transport.revoke(cardID: entry.cardID, reason: retryReason) {
            case .revoked:
                remove(cardID: entry.cardID)
            case .transportError(let detail):
                updateLastError(cardID: entry.cardID, lastError: detail)
                return
            case .refused(let reason):
                updateLastError(cardID: entry.cardID, lastError: reason)
            case .malformedResponse(let detail):
                updateLastError(cardID: entry.cardID, lastError: detail)
            case .serverCertificateRefused(let reason):
                updateLastError(cardID: entry.cardID, lastError: "server_certificate_refused: \(reason)")
            }
        }
    }

    /// Removes `cardID`'s entry, if one exists. A no-op otherwise.
    public func remove(cardID: String) {
        lock.lock()
        defer { lock.unlock() }
        var entries = loadLocked()
        entries.removeAll { $0.cardID == cardID }
        writeLocked(entries)
    }

    /// Loads the file, or `[]` for one that is missing, unreadable or
    /// malformed — a caller's own entries list is never contaminated by a
    /// custody error (wrong mode, wrong owner) or a parse failure on an
    /// entry; this file is the daemon's own write, and the custody check
    /// `KeyFileStore.read` already runs is the one locked key readers
    /// trust, not something this type relaxes.
    private func loadLocked() -> [PendingRevocationEntry] {
        guard FileManager.default.fileExists(atPath: keyFileStore.fileURL.path) else { return [] }
        do {
            let data = try keyFileStore.read()
            guard let array = try JSONSerialization.jsonObject(with: data) as? [[String: Any]] else {
                return []
            }
            let formatter = ISO8601DateFormatter()
            return array.compactMap { object -> PendingRevocationEntry? in
                guard let cardID = object["card_id"] as? String, !cardID.isEmpty,
                      let reason = object["reason"] as? String,
                      let recordedAtString = object["recorded_at"] as? String,
                      let recordedAt = formatter.date(from: recordedAtString)
                else { return nil }
                // A file written before issue_01M7NZWR2ECB12B8N18FQY5WQR has no
                // `last_error` key; such an entry loads with it empty and keeps
                // its stored `reason`, which there holds a past transport
                // failure rather than the caller's own revoke reason — that
                // original reason cannot be recovered.
                let lastError = object["last_error"] as? String ?? ""
                return PendingRevocationEntry(cardID: cardID, reason: reason, lastError: lastError, recordedAt: recordedAt)
            }
        } catch {
            logSink("op=pending_revocation result=read_failed detail=\(error)")
            return []
        }
    }

    private func writeLocked(_ entries: [PendingRevocationEntry]) {
        let formatter = ISO8601DateFormatter()
        let array = entries.map { entry -> [String: Any] in
            [
                "card_id": entry.cardID, "reason": entry.reason, "last_error": entry.lastError,
                "recorded_at": formatter.string(from: entry.recordedAt),
            ]
        }
        do {
            let data = try JSONSerialization.data(withJSONObject: array)
            try keyFileStore.write(data)
        } catch {
            logSink("op=pending_revocation result=write_failed detail=\(error)")
        }
    }
}
