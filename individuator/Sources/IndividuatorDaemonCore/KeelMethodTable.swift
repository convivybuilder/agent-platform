import Foundation

/// Dispatches a Deck-to-Keel wire verb to its handler, by name (CQ·688).
/// `host-name` is the only real entry this item builds; the sixteen
/// session-agent verbs land in a later item and plug into this same table.
/// A verb this table does not carry — an unrecognised name, or `merge`,
/// which the contract names and this item deliberately leaves unbuilt —
/// answers `no_such_method` through the same fallthrough, not a special
/// case: `merge` needs no entry of its own to be refused correctly.
public struct KeelMethodTable {
    public typealias Handler = () -> KeelResponse

    private var handlers: [String: Handler]

    public init() {
        handlers = ["host-name": Self.hostName]
    }

    /// Test-only seam: registers a verb with no filesystem or syscall
    /// dependency, so a dispatch test can exercise the table itself
    /// without going through `HostNameVerb`.
    public mutating func register(_ verb: String, handler: @escaping Handler) {
        handlers[verb] = handler
    }

    public func dispatch(verb: String) -> KeelResponse {
        guard let handler = handlers[verb] else {
            return KeelEnvelope.error(.noSuchMethod, message: "the endpoint does not serve this verb")
        }
        return handler()
    }

    private static func hostName() -> KeelResponse {
        do {
            return KeelEnvelope.ok(["host_name": try HostNameVerb.shortName()])
        } catch {
            return KeelEnvelope.error(.unavailable, message: "\(error)")
        }
    }
}
