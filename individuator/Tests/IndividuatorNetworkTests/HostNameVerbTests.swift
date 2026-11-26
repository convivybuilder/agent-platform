import Foundation
import Testing
@testable import IndividuatorDaemonCore
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// `HostNameVerb` (CQ·688; platform/contracts/deck-keel-wire, "`host-name`
/// replaces `hostname -s` through a login shell... It is the smallest real
/// verb and the right one to move first."). The whole point of this verb
/// is that it never falls back to a remote-shell-shaped mechanism, so this
/// suite proves both that it calls the syscall it claims to, with the
/// injected spy standing in for `gethostname(2)`, and that the production
/// source never references a process-spawning API at all.
struct HostNameVerbTests {
    @Test func callsTheInjectedSyscallExactlyOnceAndReturnsItsShortName() throws {
        var callCount = 0
        let name = try HostNameVerb.shortName(syscall: { buffer, size in
            callCount += 1
            let bytes = Array("synthetic-host.example.internal".utf8CString)
            #expect(bytes.count <= size)
            for (i, byte) in bytes.enumerated() { buffer[i] = byte }
            return 0
        })
        #expect(callCount == 1)
        #expect(name == "synthetic-host")
    }

    @Test func aNameWithNoDotIsReturnedWhole() throws {
        let name = try HostNameVerb.shortName(syscall: { buffer, _ in
            let bytes = Array("synthetic-host".utf8CString)
            for (i, byte) in bytes.enumerated() { buffer[i] = byte }
            return 0
        })
        #expect(name == "synthetic-host")
    }

    @Test func aFailingSyscallThrows() {
        #expect(throws: HostNameVerb.Error.self) {
            _ = try HostNameVerb.shortName(syscall: { _, _ in
                errno = EFAULT
                return -1
            })
        }
    }

    /// The real, uninjected path: proves `shortName()`'s own default
    /// argument actually calls the system `gethostname(2)` rather than
    /// some other stand-in — the production wiring the tests above, with
    /// their own injected spy, cannot see.
    @Test func theRealSyscallAnswersANonEmptyName() throws {
        #expect(!(try HostNameVerb.shortName()).isEmpty)
    }

    /// Reads this verb's own source rather than asserting on a runtime
    /// effect — the Swift equivalent of the Python side of this codebase
    /// grepping for a function's own source via `inspect.getsource`: a
    /// static substring absence a test can check without needing to
    /// actually spawn a process to prove its absence.
    @Test func sourceNeverReferencesAProcessOrPosixSpawn() throws {
        let sourcePath = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("Sources/IndividuatorDaemonCore/HostNameVerb.swift")
        let source = try String(contentsOf: sourcePath, encoding: .utf8)
        #expect(!source.contains("Process("))
        #expect(!source.contains("posix_spawn"))
        #expect(!source.contains("NSTask"))
    }
}
