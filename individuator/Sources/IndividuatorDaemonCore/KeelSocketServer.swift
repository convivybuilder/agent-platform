import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

public enum KeelSocketServerError: Error, CustomStringConvertible {
    case socketCreateFailed(errno: Int32)
    case pathTooLong(String)
    case bindFailed(errno: Int32)
    case listenFailed(errno: Int32)

    public var description: String {
        switch self {
        case .socketCreateFailed(let err): return "socket() failed (errno \(err))"
        case .pathTooLong(let path): return "socket path too long for sockaddr_un: \(path)"
        case .bindFailed(let err): return "bind() failed (errno \(err))"
        case .listenFailed(let err): return "listen() failed (errno \(err))"
        }
    }
}

/// The root daemon's accept loop for the Keel socket (CQ·688; platform/
/// contracts/deck-keel-wire) — thin IO glue around `KeelConnectionHandler`,
/// which is where every actual decision (verb dispatch, the envelope) is
/// made and tested. Threaded, one `Thread` per accepted connection, the
/// same shape `ForwardingSocketServer` uses and for the same reason: this
/// socket serves every account on the machine rather than one admitted
/// account, so a slow or stuck peer must not stall any other account's
/// request — see that type's own doc comment for the full reasoning.
public final class KeelSocketServer {
    private let socketPath: String
    private let handler: KeelConnectionHandler
    private let requiredDirectoryOwnerUID: uid_t
    private let prepareDirectory: (String, String, uid_t) throws -> Void
    private var listenFD: Int32 = -1

    public convenience init(socketPath: String, handler: KeelConnectionHandler, requiredDirectoryOwnerUID: uid_t = 0) {
        self.init(
            socketPath: socketPath, handler: handler, requiredDirectoryOwnerUID: requiredDirectoryOwnerUID,
            prepareDirectory: DaemonSocketDirectory.prepare)
    }

    /// Test-only seam, the same one `ForwardingSocketServer` carries for
    /// the same reason: `DaemonSocketDirectory.prepare`'s ancestor walk
    /// starts at the real filesystem root, which no non-root test process
    /// can ever satisfy, for any directory. A test supplies a check against
    /// its own synthetic directory instead; production keeps calling the
    /// real, unconditional `prepare` above.
    init(
        socketPath: String, handler: KeelConnectionHandler, requiredDirectoryOwnerUID: uid_t = 0,
        prepareDirectory: @escaping (String, String, uid_t) throws -> Void
    ) {
        self.socketPath = socketPath
        self.handler = handler
        self.requiredDirectoryOwnerUID = requiredDirectoryOwnerUID
        self.prepareDirectory = prepareDirectory
    }

    /// Binds and listens, then accepts connections forever, handing each
    /// one to `handler.handle` on its own thread. Never returns under
    /// normal operation.
    public func run() throws {
        try bindAndListen()
        while true {
            let clientFD = accept(listenFD, nil, nil)
            guard clientFD >= 0 else { continue }
            SocketIO.setNoSIGPIPE(fileDescriptor: clientFD)
            let handler = self.handler
            Thread.detachNewThread { handler.handle(fileDescriptor: clientFD) }
        }
    }

    private func bindAndListen() throws {
        // Re-verified on every start, exactly as the register and
        // forwarding sockets' own servers do — see `RegisterSocketServer`'s
        // own doc comment for why (launchd's `KeepAlive`, the TOCTOU this
        // closes).
        try prepareDirectory(
            (socketPath as NSString).deletingLastPathComponent, socketPath, requiredDirectoryOwnerUID)

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw KeelSocketServerError.socketCreateFailed(errno: errno) }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8)
        let capacity = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count < capacity else {
            close(fd)
            throw KeelSocketServerError.pathTooLong(socketPath)
        }
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            let buffer = raw.bindMemory(to: UInt8.self)
            for (i, byte) in pathBytes.enumerated() { buffer[i] = byte }
            buffer[pathBytes.count] = 0
        }

        let size = MemoryLayout<sockaddr_un>.size
        let bindResult = withUnsafePointer(to: &addr) { ptr -> Int32 in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(size)) }
        }
        guard bindResult == 0 else {
            let err = errno
            close(fd)
            throw KeelSocketServerError.bindFailed(errno: err)
        }

        // Mode 0666, the same reasoning as the register and forwarding
        // sockets' own files: this is owned by root, and the real access
        // control — not yet built, per the contract's own "the access
        // control inverts" section — is an application-layer check on top
        // of this socket, never this file's mode.
        chmod(socketPath, 0o666)

        guard listen(fd, 16) == 0 else {
            let err = errno
            close(fd)
            throw KeelSocketServerError.listenFailed(errno: err)
        }
        listenFD = fd
    }
}
