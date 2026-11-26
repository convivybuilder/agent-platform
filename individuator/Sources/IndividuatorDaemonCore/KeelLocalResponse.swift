import Foundation

/// Writes a `KeelEnvelope`'s already-encoded bytes back on the Keel socket
/// as a plain HTTP/1.1 response (CQ·688) — the one local response shape
/// this socket ever writes for a request that reached a verb. A request
/// the HTTP reader itself refused before any verb ran (malformed framing,
/// a read timeout) never reaches here; `KeelConnectionHandler` answers
/// those with `ForwardingLocalResponse.writeRefusal` instead, the same
/// plain-text local refusal the forwarding socket already writes for its
/// own transport-level failures.
enum KeelLocalResponse {
    static func write(fileDescriptor: Int32, response: KeelResponse) {
        var head = "HTTP/1.1 \(response.statusCode) \(reasonPhrase(for: response.statusCode))\r\n"
        head += "Content-Type: application/json\r\n"
        head += "Content-Length: \(response.bodyBytes.count)\r\n"
        head += "Connection: close\r\n\r\n"
        var data = Data(head.utf8)
        data.append(contentsOf: response.bodyBytes)
        SocketIO.writeAll(fileDescriptor: fileDescriptor, data: data)
    }

    /// Covers exactly the statuses `KeelErrorKind.httpStatusCode` and
    /// `KeelEnvelope.ok`'s own 200 can produce — never a general-purpose
    /// HTTP reason-phrase table.
    private static func reasonPhrase(for statusCode: Int) -> String {
        switch statusCode {
        case 200: return "OK"
        case 401: return "Unauthorized"
        case 403: return "Forbidden"
        case 404: return "Not Found"
        case 409: return "Conflict"
        case 503: return "Service Unavailable"
        default: return "OK"
        }
    }
}
