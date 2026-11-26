import Foundation
import Testing
@testable import IndividuatorDaemonCore
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

extension PoolBlockingIntegrationSuites {

/// Starts a real `KeelSocketServer` on a temporary `AF_UNIX` socket and
/// round-trips `host-name` over it (CQ·688; platform/contracts/deck-keel-
/// wire, "Executable check... A round trip in CI against `host-name`, the
/// smallest verb, once it exists."). Nested under `PoolBlockingIntegrationSuites`
/// for the same reason `ForwardingSocketServerTests` is — see that type's
/// own doc comment: this suite makes a real, blocking `connect()`/`read()`
/// directly on a test body, and that must be serialized against every
/// other suite in this target doing the same, not merely against its own
/// sibling tests.
@Suite(.serialized, .timeLimit(.minutes(2))) struct KeelSocketServerTests {
    /// The same positive-control idiom `ForwardingSocketServerTests` and
    /// `DaemonSocketDirectoryTests` each carry their own copy of: proves
    /// the sandbox allows an `AF_UNIX` `bind()` at all before this file's
    /// one test relies on it.
    private static let canBindAFUnixSocket: Bool = {
        let path = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(path.utf8)
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            let buffer = raw.bindMemory(to: UInt8.self)
            for (i, byte) in pathBytes.enumerated() { buffer[i] = byte }
            buffer[pathBytes.count] = 0
        }
        let size = MemoryLayout<sockaddr_un>.size
        let ok = withUnsafePointer(to: &addr) { ptr -> Bool in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(size)) == 0 }
        }
        if ok { unlink(path) }
        return ok
    }()

    private static let requireBoundSocketTests: Bool =
        ProcessInfo.processInfo.environment["INDIVIDUATOR_REQUIRE_MTLS_INTEGRATION_TEST"] != nil

    private static func canRunBoundSocketTest() -> Bool {
        if canBindAFUnixSocket { return true }
        if requireBoundSocketTests {
            let message = "KeelSocketServerTests cannot run (the sandbox refuses AF_UNIX bind) and "
                + "INDIVIDUATOR_REQUIRE_MTLS_INTEGRATION_TEST is set, so CI requires it to run rather than skip"
            Issue.record("\(message)")
        }
        return false
    }

    /// Builds the server short enough to stay under `sockaddr_un`'s
    /// `sun_path` limit, and supplies `KeelSocketServer`'s own test-only
    /// `prepareDirectory` seam so `bindAndListen` validates this synthetic
    /// directory rather than walking the real filesystem root — see
    /// `KeelSocketServer`'s own doc comment, and `ForwardingSocketServerTests
    /// .makeServer` for the identical reasoning on the forwarding socket.
    private func makeServer() throws -> (server: KeelSocketServer, socketPath: String) {
        let suffix = UUID().uuidString.prefix(8)
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("kss-\(suffix)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        chmod(dir.path, 0o755)
        let socketPath = dir.appendingPathComponent("s").path

        let server = KeelSocketServer(
            socketPath: socketPath, handler: KeelConnectionHandler(methods: KeelMethodTable()),
            requiredDirectoryOwnerUID: getuid(),
            prepareDirectory: { directoryPath, socketPath, requiredOwnerUID in
                try DaemonSocketDirectory.prepareDirectory(path: directoryPath, requiredOwnerUID: requiredOwnerUID)
                try DaemonSocketDirectory.removeStaleSocketIfSafe(socketPath: socketPath, requiredOwnerUID: requiredOwnerUID)
            })
        return (server, socketPath)
    }

    private final class ThrownErrorBox {
        private let lock = NSLock()
        private var error: Error?
        func set(_ error: Error) { lock.lock(); self.error = error; lock.unlock() }
        var value: Error? { lock.lock(); defer { lock.unlock() }; return error }
    }

    private func startServer(_ server: KeelSocketServer, errorBox: ThrownErrorBox) {
        let thread = Thread {
            do { try server.run() } catch { errorBox.set(error) }
        }
        thread.start()
    }

    private func connectWithRetry(to path: String) -> Int32? {
        let deadline = Date().addingTimeInterval(1.0)
        while Date() < deadline {
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else { return nil }
            var addr = sockaddr_un()
            addr.sun_family = sa_family_t(AF_UNIX)
            let pathBytes = Array(path.utf8)
            withUnsafeMutableBytes(of: &addr.sun_path) { raw in
                let buffer = raw.bindMemory(to: UInt8.self)
                for (i, byte) in pathBytes.enumerated() { buffer[i] = byte }
                buffer[pathBytes.count] = 0
            }
            let size = MemoryLayout<sockaddr_un>.size
            let result = withUnsafePointer(to: &addr) { ptr -> Int32 in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(size)) }
            }
            if result == 0 {
                SocketIO.setNoSIGPIPE(fileDescriptor: fd)
                return fd
            }
            close(fd)
            Thread.sleep(forTimeInterval: 0.01)
        }
        return nil
    }

    private func sendRaw(_ fd: Int32, _ text: String) {
        let data = Data(text.utf8)
        data.withUnsafeBytes { ptr in _ = write(fd, ptr.baseAddress, ptr.count) }
    }

    private func readAllUntilClose(_ fd: Int32, deadline: TimeInterval = 5.0) -> [UInt8] {
        var result: [UInt8] = []
        var buffer = [UInt8](repeating: 0, count: 4096)
        let giveUpAt = Date().addingTimeInterval(deadline)
        while true {
            let remaining = giveUpAt.timeIntervalSinceNow
            guard remaining > 0 else { break }
            var fds = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let sliceMs = Int32(min(remaining, 1) * 1000)
            let rv = poll(&fds, 1, max(sliceMs, 0))
            if rv < 0 {
                if errno == EINTR { continue }
                break
            }
            if rv == 0 { continue }
            let n = buffer.withUnsafeMutableBytes { ptr in read(fd, ptr.baseAddress, 4096) }
            if n <= 0 { break }
            result.append(contentsOf: buffer[0..<n])
        }
        return result
    }

    @Test func hostNameRoundTripsOverARealSocket() throws {
        guard Self.canRunBoundSocketTest() else { return }
        let (server, socketPath) = try makeServer()
        let errorBox = ThrownErrorBox()
        startServer(server, errorBox: errorBox)

        guard let fd = connectWithRetry(to: socketPath) else {
            let detail = errorBox.value.map { "\($0)" } ?? "(server.run() has not thrown anything yet)"
            Issue.record("could not connect to the Keel socket: \(detail)")
            return
        }
        defer { close(fd) }
        sendRaw(fd, "GET /host-name HTTP/1.1\r\nHost: test\r\n\r\n")

        let response = String(decoding: readAllUntilClose(fd), as: UTF8.self)
        #expect(response.hasPrefix("HTTP/1.1 200"))
        guard let bodyStart = response.range(of: "\r\n\r\n") else {
            Issue.record("no header/body separator in the response: \(response)")
            return
        }
        let body = String(response[bodyStart.upperBound...])
        let decoded = try JSONSerialization.jsonObject(with: Data(body.utf8)) as! NSDictionary
        #expect((decoded["ok"] as? Bool) == true)
        let result = decoded["result"] as? NSDictionary
        #expect((result?["host_name"] as? String)?.isEmpty == false)
    }

    @Test func anUnrecognisedVerbRoundTripsNoSuchMethod() throws {
        guard Self.canRunBoundSocketTest() else { return }
        let (server, socketPath) = try makeServer()
        let errorBox = ThrownErrorBox()
        startServer(server, errorBox: errorBox)

        guard let fd = connectWithRetry(to: socketPath) else {
            let detail = errorBox.value.map { "\($0)" } ?? "(server.run() has not thrown anything yet)"
            Issue.record("could not connect to the Keel socket: \(detail)")
            return
        }
        defer { close(fd) }
        sendRaw(fd, "GET /merge HTTP/1.1\r\nHost: test\r\n\r\n")

        let response = String(decoding: readAllUntilClose(fd), as: UTF8.self)
        #expect(response.hasPrefix("HTTP/1.1 404"))
        guard let bodyStart = response.range(of: "\r\n\r\n") else {
            Issue.record("no header/body separator in the response: \(response)")
            return
        }
        let body = String(response[bodyStart.upperBound...])
        let decoded = try JSONSerialization.jsonObject(with: Data(body.utf8)) as! NSDictionary
        let error = decoded["error"] as? NSDictionary
        #expect((error?["kind"] as? String) == "no_such_method")
    }
}

} // extension PoolBlockingIntegrationSuites
