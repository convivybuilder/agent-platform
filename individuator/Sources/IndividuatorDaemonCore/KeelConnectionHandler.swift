import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// Handles exactly one already-accepted connection to the Keel socket
/// (CQ·688; platform/contracts/deck-keel-wire). Reads one HTTP/1 request
/// with the same bounded reader the forwarding socket uses
/// (`ForwardingHTTPRequestReader`), extracts the verb name from the
/// request's path, dispatches it through `methods`, and writes back the
/// envelope the dispatched handler built.
///
/// A request the HTTP reader itself refuses — malformed, mis-framed, or
/// timed out — never reaches a verb at all: that is a transport-level
/// failure of the framing this socket carries requests in, not a question
/// any verb answered, so it gets a plain local text refusal rather than the
/// envelope, the same shape the forwarding socket already writes for its
/// own transport-level failures.
public struct KeelConnectionHandler {
    public let methods: KeelMethodTable
    public let requestReadTimeoutSeconds: TimeInterval

    public init(
        methods: KeelMethodTable,
        requestReadTimeoutSeconds: TimeInterval = ForwardingHTTPRequestReader.defaultTimeoutSeconds
    ) {
        self.methods = methods
        self.requestReadTimeoutSeconds = requestReadTimeoutSeconds
    }

    public func handle(fileDescriptor: Int32) {
        defer { close(fileDescriptor) }
        SocketIO.setNoSIGPIPE(fileDescriptor: fileDescriptor)

        switch ForwardingHTTPRequestReader.read(fileDescriptor: fileDescriptor, timeoutSeconds: requestReadTimeoutSeconds) {
        case .malformed(_, let detail):
            ForwardingLocalResponse.writeRefusal(
                fileDescriptor: fileDescriptor, statusCode: 400, reasonPhrase: "Bad Request", detail: detail)
        case .framingRefused(_, let reason):
            ForwardingLocalResponse.writeRefusal(
                fileDescriptor: fileDescriptor, statusCode: 400, reasonPhrase: "Bad Request",
                detail: reason.description)
        case .timedOut(let detail):
            ForwardingLocalResponse.writeRefusal(
                fileDescriptor: fileDescriptor, statusCode: 408, reasonPhrase: "Request Timeout", detail: detail)
        case .success(_, let target, _, _):
            let response = methods.dispatch(verb: Self.verbName(fromTarget: target))
            KeelLocalResponse.write(fileDescriptor: fileDescriptor, response: response)
        }
    }

    /// The verb name a request names: its target's path with the leading
    /// `/` and any query string removed. `/host-name?x=1` and `/host-name`
    /// both name the verb `host-name` — this item's one verb takes no
    /// query parameter, so nothing here ever looks at one.
    static func verbName(fromTarget target: [UInt8]) -> String {
        let withoutQuery = target.split(separator: UInt8(ascii: "?"), maxSplits: 1, omittingEmptySubsequences: false)[0]
        let path = String(decoding: withoutQuery, as: UTF8.self)
        return path.hasPrefix("/") ? String(path.dropFirst()) : path
    }
}
