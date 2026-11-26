import Foundation
import Testing
@testable import IndividuatorDaemonCore
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// `PathContainmentWalker` (CQ·688; platform/contracts/deck-keel-wire,
/// platform/contracts/session-agent-api). No verb in this item takes a
/// path, so this type is exercised directly rather than through a verb —
/// the sixteen session verbs that will have one use this same,
/// already-tested walker later, reading or writing through the descriptor
/// an `.opened` outcome carries rather than reopening the path.
struct PathContainmentWalkerTests {
    /// The number of file descriptors currently open in this process,
    /// used to show a `.contained`/`.noSuchPath` walk leaks none of the
    /// intermediate descriptors it opens along the way.
    private func openFileDescriptorCount() throws -> Int {
        try FileManager.default.contentsOfDirectory(atPath: "/dev/fd").count
    }

    private func makeTempDirectory() throws -> URL {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("pcw-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    @Test func aPathThatResolvesInsideAnAdmittedRootIsOpened() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sub = root.appendingPathComponent("sub")
        try FileManager.default.createDirectory(at: sub, withIntermediateDirectories: true)
        let leaf = sub.appendingPathComponent("leaf.txt")
        try Data("hi".utf8).write(to: leaf)

        var opened: [String] = []
        let outcome = PathContainmentWalker.resolve(
            path: leaf.path, admittedRoots: [root.path], onComponentOpened: { opened.append($0) })

        guard case .opened(let fd) = outcome else {
            Issue.record("expected .opened, got \(outcome)")
            return
        }
        defer { close(fd) }
        #expect(opened == ["sub", "leaf.txt"])
    }

    @Test func anOpenedOutcomeCarriesADescriptorThatReadsTheLeafsOwnBytes() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let leaf = root.appendingPathComponent("leaf.txt")
        try Data("synthetic-leaf-bytes".utf8).write(to: leaf)

        let outcome = PathContainmentWalker.resolve(path: leaf.path, admittedRoots: [root.path])

        guard case .opened(let fd) = outcome else {
            Issue.record("expected .opened, got \(outcome)")
            return
        }
        defer { close(fd) }
        // The descriptor is still valid (not already closed) and reads
        // through to the same bytes a fresh open of the leaf would — this
        // is the descriptor the walk itself opened, not a reopen by name.
        #expect(fcntl(fd, F_GETFD) >= 0)
        var buffer = [UInt8](repeating: 0, count: 64)
        let bytesRead = buffer.withUnsafeMutableBytes { read(fd, $0.baseAddress, $0.count) }
        #expect(bytesRead > 0)
        #expect(String(decoding: buffer.prefix(bytesRead), as: UTF8.self) == "synthetic-leaf-bytes")
    }

    @Test func noDescriptorLeaksOnContainedOrNoSuchPathOutcomes() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let outside = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: outside) }

        // Warm-up reads let any one-off, unrelated fd churn (lazy
        // Foundation bookkeeping) settle before the baseline below is
        // taken, so the comparison isn't flaky on that noise.
        for _ in 0..<3 { _ = try openFileDescriptorCount() }
        let before = try openFileDescriptorCount()

        let iterations = 50
        for _ in 0..<iterations {
            let containedOutcome = PathContainmentWalker.resolve(
                path: outside.appendingPathComponent("escaped").path, admittedRoots: [root.path])
            #expect(containedOutcome == .contained)
            let noSuchPathOutcome = PathContainmentWalker.resolve(
                path: root.appendingPathComponent("missing").path, admittedRoots: [root.path])
            #expect(noSuchPathOutcome == .noSuchPath)
        }

        let after = try openFileDescriptorCount()
        // A real per-call leak would grow with `iterations` (100+ here);
        // unrelated background fd churn would not, so a small fixed
        // tolerance tells the two apart without the exact count flaking.
        #expect(after <= before + 2)
    }

    @Test func aMissingLeafInsideTheRootsAnswersNoSuchPath() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let missing = root.appendingPathComponent("does-not-exist")

        let outcome = PathContainmentWalker.resolve(path: missing.path, admittedRoots: [root.path])
        #expect(outcome == .noSuchPath)
    }

    @Test func aPathOutsideEveryRootAnswersContainedWhetherItsTargetExistsOrNot() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let outsideDir = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: outsideDir) }
        let existingOutsideFile = outsideDir.appendingPathComponent("real.txt")
        try Data("hi".utf8).write(to: existingOutsideFile)
        let missingOutsideFile = outsideDir.appendingPathComponent("not-real.txt")

        var openedForExisting: [String] = []
        let existingOutcome = PathContainmentWalker.resolve(
            path: existingOutsideFile.path, admittedRoots: [root.path],
            onComponentOpened: { openedForExisting.append($0) })
        var openedForMissing: [String] = []
        let missingOutcome = PathContainmentWalker.resolve(
            path: missingOutsideFile.path, admittedRoots: [root.path],
            onComponentOpened: { openedForMissing.append($0) })

        #expect(existingOutcome == .contained)
        #expect(missingOutcome == .contained)
        // Neither path is lexically inside `root`, so neither ever reaches
        // the filesystem walk at all — this is what makes an existing and
        // a missing target outside the roots indistinguishable.
        #expect(openedForExisting.isEmpty)
        #expect(openedForMissing.isEmpty)

        // The two refusals carry no information that would tell them
        // apart: the same claim, made at the wire layer the envelope
        // writes — see `KeelEnvelopeFixtureTests` for the fixture-level
        // version of this same byte-identity requirement.
        let existingResponse = KeelEnvelope.error(.contained, message: "the path resolved outside the admitted roots")
        let missingResponse = KeelEnvelope.error(.contained, message: "the path resolved outside the admitted roots")
        #expect(existingResponse.bodyBytes == missingResponse.bodyBytes)
    }

    @Test func aSymlinkInsideARootPointingOutsideAnswersContainedAndTheWalkStopsThere() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let outside = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: outside) }

        let sub = root.appendingPathComponent("sub")
        try FileManager.default.createDirectory(at: sub, withIntermediateDirectories: true)
        let escape = sub.appendingPathComponent("escape")
        try FileManager.default.createSymbolicLink(at: escape, withDestinationURL: outside)
        // Neither of these is ever created: if the walk continued past the
        // symlink it would eventually have to resolve one of these names,
        // and it must never even be asked to.
        let path = escape.appendingPathComponent("trap").appendingPathComponent("leaf").path

        var opened: [String] = []
        let outcome = PathContainmentWalker.resolve(
            path: path, admittedRoots: [root.path], onComponentOpened: { opened.append($0) })

        #expect(outcome == .contained)
        // `sub` opened fine (a real directory); `escape` itself is where
        // the walk fails (ELOOP, so it is never recorded as opened), and
        // `trap`/`leaf` — the components past the escape — are never named
        // at all, which is the property this test exists to show.
        #expect(opened == ["sub"])
        #expect(!opened.contains("trap"))
        #expect(!opened.contains("leaf"))
    }

    @Test func aNonLeafComponentThatIsARegularFileAnswersNoSuchPathNotContained() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sub = root.appendingPathComponent("sub")
        try Data("not a directory".utf8).write(to: sub)
        let path = sub.appendingPathComponent("leaf").path

        let outcome = PathContainmentWalker.resolve(path: path, admittedRoots: [root.path])

        // `sub` is lexically inside `root` and contains no symlink; it is
        // simply not a directory, so the walk cannot descend into it. The
        // contract reserves `contained` for a path outside the roots or a
        // symlink escaping one — neither is true here.
        #expect(outcome == .noSuchPath)
    }

    @Test func aMissingIntermediateDirectoryInsideTheRootsAnswersNoSuchPath() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let path = root.appendingPathComponent("no-such-dir").appendingPathComponent("leaf").path

        let outcome = PathContainmentWalker.resolve(path: path, admittedRoots: [root.path])

        #expect(outcome == .noSuchPath)
    }

    @Test func aRelativePathIsRefusedLexicallyWithNoFilesystemAccess() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        var opened: [String] = []
        let outcome = PathContainmentWalker.resolve(
            path: "relative/leaf", admittedRoots: [root.path], onComponentOpened: { opened.append($0) })
        #expect(outcome == .contained)
        #expect(opened.isEmpty)
    }

    @Test func aDotDotSegmentIsRefusedLexicallyEvenWhenTheStringPrefixMatchesARoot() throws {
        let root = try makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let path = root.appendingPathComponent("sub").path + "/../leaf"
        let outcome = PathContainmentWalker.resolve(path: path, admittedRoots: [root.path])
        #expect(outcome == .contained)
    }
}
