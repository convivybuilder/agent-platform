import CryptoKit
import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// What one redeemed library card is, in the root daemon's memory alone
/// (E15·2 slice S3, platform/specs/library-card-client-plan PR 2): the
/// card's secret — presented upstream as `Authorization: Bearer
/// <cardSecret>`, never returned to anything this daemon serves locally —
/// its `card_id`, the protocol version it was redeemed under, the run it
/// was redeemed for, and the uid of the connection that redeemed it.
///
/// Why a `lookup` is refused. Two cases, the same split
/// `SessionLookupFailure` makes for the identical reason: a caller can tell
/// "this handle was never registered, or has expired since a daemon
/// restart" apart from "this handle exists, but not for you", without the
/// second case ever naming the uid that actually holds it.
public enum CardLookupFailure: Error, Equatable {
    case unknownHandle
    case uidMismatch
}

/// Never `Codable`, `CustomStringConvertible`, or otherwise reflectable in
/// a way that would let string interpolation or a `print`/log call reach
/// `cardSecret` by accident — the same discipline `SessionEntry` already
/// states for the Bosun's own session token, for the identical reason.
public struct CardEntry: Equatable {
    public let cardSecret: String
    public let cardID: String
    public let protocolVersion: Int
    public let runID: String
    public let registeringUID: uid_t

    public init(cardSecret: String, cardID: String, protocolVersion: Int, runID: String, registeringUID: uid_t) {
        self.cardSecret = cardSecret
        self.cardID = cardID
        self.protocolVersion = protocolVersion
        self.runID = runID
        self.registeringUID = registeringUID
    }
}

/// The root daemon's in-memory map from an opaque handle to one redeemed
/// library card (E15·2 slice S3). `redeem_card` on `RegisterRequestHandler`
/// stores an entry here and returns only the handle; the card's own secret
/// never leaves this table — the same shape `SessionTable` already
/// establishes for the Bosun's session token, and for the identical
/// reason: whichever process holds the handle can act under the card, so
/// the handle's confidentiality is what the daemon actually protects.
///
/// The table lives in memory alone — never written to disk, never logged.
/// `entries` is `private`, `CardEntry` carries no `CustomStringConvertible`/
/// `Codable` conformance that could render `cardSecret`, and this file
/// contains no `print`, no `description`, and no interpolation of an entry
/// or its secret. A daemon restart starts a fresh, empty table, so every
/// card it held is gone from here — the Library's own row for each is the
/// durable record, and the daemon never reconciles against it: "a restart
/// empties the table" is read-plan text an operator is told to act on, not
/// something this type sweeps up after itself.
public final class CardTable {
    private var entries: [String: CardEntry] = [:]
    private let lock = NSLock()

    public init() {}

    /// Mints a fresh handle, stores `entry` under it, and returns the
    /// handle. Each call's handle comes from a fresh 32-byte (256-bit) draw
    /// of `CryptoKit`'s own CSPRNG-backed `SymmetricKey`, the same
    /// randomness source `SessionTable.generateHandleBytes` already trusts
    /// for the identical purpose.
    @discardableResult
    public func register(
        cardSecret: String, cardID: String, protocolVersion: Int, runID: String, registeringUID: uid_t
    ) -> String {
        let handleBytes = Self.generateHandleBytes()
        let handle = Data(handleBytes).base64EncodedString()
        let entry = CardEntry(
            cardSecret: cardSecret, cardID: cardID, protocolVersion: protocolVersion, runID: runID,
            registeringUID: registeringUID)
        lock.lock()
        entries[handle] = entry
        lock.unlock()
        return handle
    }

    /// Removes and returns every entry whose `runID` matches AND whose
    /// `registeringUID` is `callerUID` — `end_run_cards`'s own operation
    /// (E15·2 slice S3). A card another uid registered under the same
    /// `runID` is left exactly as it was, not merely unreturned: the register
    /// socket admits more than one uid, a run id is not a secret, and
    /// `registeringUID` is what every entry carries for exactly this check,
    /// the same role `SessionTable.lookup`'s `peerUID` comparison plays for
    /// the Bosun's own session handle. Every OTHER run's entries are also
    /// left exactly as they were: the build plan's own test list names this
    /// by name ("ending one run's cards leaves another's").
    @discardableResult
    public func removeEntries(forRunID runID: String, callerUID: uid_t) -> [CardEntry] {
        lock.lock()
        defer { lock.unlock() }
        let matchingKeys = entries.keys.filter {
            guard let entry = entries[$0] else { return false }
            return entry.runID == runID && entry.registeringUID == callerUID
        }
        var removed: [CardEntry] = []
        for key in matchingKeys {
            if let entry = entries.removeValue(forKey: key) {
                removed.append(entry)
            }
        }
        return removed
    }

    /// Resolves `handle` for the connection whose real (kernel-reported) uid
    /// is `peerUID` — the forwarding socket's own use (E15·2 slice S4): a
    /// handle registered under a different uid refuses with `.uidMismatch`,
    /// never `.unknownHandle`, so a caller this refuses learns nothing about
    /// who actually holds it. Compares every stored handle in constant time,
    /// the same reason and the same shape as `SessionTable.lookup`.
    public func lookup(handle: String, peerUID: uid_t) -> Result<CardEntry, CardLookupFailure> {
        guard let presentedData = Data(base64Encoded: handle) else {
            return .failure(.unknownHandle)
        }
        let presented = [UInt8](presentedData)

        lock.lock()
        let snapshot = entries
        lock.unlock()

        var matched: CardEntry?
        for (storedHandle, storedEntry) in snapshot {
            guard let storedData = Data(base64Encoded: storedHandle) else { continue }
            if Self.constantTimeEqual(presented, [UInt8](storedData)) {
                matched = storedEntry
            }
        }

        guard let entry = matched else {
            return .failure(.unknownHandle)
        }
        guard entry.registeringUID == peerUID else {
            return .failure(.uidMismatch)
        }
        return .success(entry)
    }

    /// `true` only when `a` and `b` are the same length and every byte
    /// matches; always walks every byte of the longer comparison it makes,
    /// so its running time for two handles of the same length depends only
    /// on that length, never on where the first differing byte falls.
    private static func constantTimeEqual(_ a: [UInt8], _ b: [UInt8]) -> Bool {
        guard a.count == b.count else { return false }
        var difference: UInt8 = 0
        for i in 0..<a.count {
            difference |= a[i] ^ b[i]
        }
        return difference == 0
    }

    private static func generateHandleBytes() -> [UInt8] {
        let key = SymmetricKey(size: .bits256)
        return key.withUnsafeBytes { Array($0) }
    }
}
