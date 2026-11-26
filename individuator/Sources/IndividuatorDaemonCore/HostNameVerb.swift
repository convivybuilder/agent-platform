import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// Answers `host-name` (platform/contracts/deck-keel-wire): "replaces
/// `hostname -s` through a login shell" — the machine's short host name,
/// the system host name up to its first dot. Calls `gethostname(2)`
/// directly and starts no process; removing the dependency on a remote
/// shell existing at all is this verb's whole reason to exist, so nothing
/// in this file may shell out, fork, or otherwise spawn a child process.
public enum HostNameVerb {
    public enum Error: Swift.Error, CustomStringConvertible {
        case gethostnameFailed(errno: Int32)

        public var description: String {
            switch self {
            case .gethostnameFailed(let err): return "gethostname(2) failed (errno \(err))"
            }
        }
    }

    /// The exact signature `gethostname(2)` has on both Darwin and Glibc,
    /// injected so a test can prove this type calls the syscall — and
    /// nothing else — without patching the real one.
    public typealias GetHostNameSyscall = (UnsafeMutablePointer<CChar>, Int) -> Int32

    /// `gethostname(2)`'s own buffer limit on both platforms (`MAXHOSTNAMELEN`
    /// Darwin, `HOST_NAME_MAX` glibc, both well under this), plus room for a
    /// trailing NUL this function never relies on `gethostname` to have
    /// written — `String(cString:)` below need not scan past it.
    private static let bufferSize = 256

    public static func shortName(syscall: GetHostNameSyscall = systemGetHostName) throws -> String {
        var buffer = [CChar](repeating: 0, count: bufferSize)
        let result = buffer.withUnsafeMutableBufferPointer { ptr -> Int32 in
            syscall(ptr.baseAddress!, ptr.count)
        }
        guard result == 0 else { throw Error.gethostnameFailed(errno: errno) }
        buffer[bufferSize - 1] = 0  // fail closed against a non-terminated buffer rather than trust the syscall
        let fullName = String(cString: buffer)
        guard let firstDot = fullName.firstIndex(of: ".") else { return fullName }
        return String(fullName[fullName.startIndex..<firstDot])
    }

    public static func systemGetHostName(_ buffer: UnsafeMutablePointer<CChar>, _ size: Int) -> Int32 {
        gethostname(buffer, size)
    }
}
