import Foundation

/// What a verb handler, or a local refusal, answers with: the HTTP status
/// this daemon writes and the envelope body (platform/contracts/deck-keel-
/// wire) encoded as JSON bytes.
public struct KeelResponse {
    public let statusCode: Int
    public let bodyBytes: [UInt8]

    public init(statusCode: Int, bodyBytes: [UInt8]) {
        self.statusCode = statusCode
        self.bodyBytes = bodyBytes
    }
}

/// Builds the Deck-to-Keel wire's envelope (platform/contracts/deck-keel-
/// wire): `{"ok": true, "result": {...}}` on success, or
/// `{"ok": false, "error": {"kind": ..., "message": ..., "detail": {...}}}`
/// on a refusal. `detail` is written even when empty — a free-form object,
/// never a null or an absent key, so a client that decodes the envelope
/// without declaring `detail`'s shape always finds an object there.
///
/// `.sortedKeys` makes every encoding of the same logical envelope produce
/// the SAME bytes: the containment walker's own contract requirement that a
/// path outside the admitted roots answers identically whether its target
/// exists or not is a claim about these exact bytes, not merely about the
/// decoded structure.
public enum KeelEnvelope {
    private static let jsonOptions: JSONSerialization.WritingOptions = [.sortedKeys]

    public static func ok(_ result: [String: Any]) -> KeelResponse {
        encode(statusCode: 200, object: ["ok": true, "result": result])
    }

    public static func error(_ kind: KeelErrorKind, message: String, detail: [String: Any] = [:]) -> KeelResponse {
        let object: [String: Any] = [
            "ok": false,
            "error": ["kind": kind.rawValue, "message": message, "detail": detail],
        ]
        return encode(statusCode: kind.httpStatusCode, object: object)
    }

    private static func encode(statusCode: Int, object: [String: Any]) -> KeelResponse {
        // `object` is always built from this file's own literal key/value
        // shapes above, never from caller-supplied data JSONSerialization
        // could refuse, so a thrown encode here would be this file's own
        // bug — `try!` rather than a refusal path with nothing sensible to
        // refuse into.
        let data = try! JSONSerialization.data(withJSONObject: object, options: jsonOptions)
        return KeelResponse(statusCode: statusCode, bodyBytes: Array(data))
    }
}
