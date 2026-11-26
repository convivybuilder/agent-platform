import Foundation
import Testing
@testable import IndividuatorCore
@testable import IndividuatorNetwork

/// `CertificateGatedCardTransport` (E15·2 slice S3): `served()` answers
/// from file custody alone, and `redeem`/`revoke` refuse without ever
/// reaching the network when either the certificate or the redeemer token
/// is missing or fails custody — the same shape
/// `CertificateGatedAuthorizationTransportTests` already covers for
/// `authorize`.
@Suite(.timeLimit(.minutes(1)))
struct CertificateGatedCardTransportTests {
    private final class RecordingCardTransport: LibraryCardNetworkTransport {
        private(set) var redeemCallCount = 0
        private(set) var revokeCallCount = 0
        let redeemOutcome: LibraryRedeemOutcome
        let revokeOutcome: LibraryRevokeOutcome
        init(redeemOutcome: LibraryRedeemOutcome, revokeOutcome: LibraryRevokeOutcome = .revoked) {
            self.redeemOutcome = redeemOutcome
            self.revokeOutcome = revokeOutcome
        }
        func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome {
            redeemCallCount += 1
            return redeemOutcome
        }
        func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome {
            revokeCallCount += 1
            return revokeOutcome
        }
    }

    private func makeTempDirectory() -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    }

    private func makeConfig() -> IndividuatorRootConfig {
        IndividuatorRootConfig(
            bosunHost: "bosun-test", bosunURIName: "convivy://machine/bosun-test",
            bosunAddress: "127.0.0.1:1", rootCAPath: "/dev/null",
            admittedAccounts: [AdmittedAccount(uid: getuid(), account: "operator")])
    }

    private func makeStores(dir: URL) -> (cert: KeyFileStore, redeemer: KeyFileStore) {
        (
            KeyFileStore(directory: dir, fileName: "machine-cert.pem", requiredOwnerUID: getuid()),
            KeyFileStore(directory: dir, fileName: "library-redeemer-token", requiredOwnerUID: getuid())
        )
    }

    // MARK: - served()

    @Test func servedIsFalseWhenNoRedeemerFileExists() throws {
        let dir = makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let (certStore, redeemerStore) = makeStores(dir: dir)
        let transport = CertificateGatedCardTransport(
            config: makeConfig(), machineKey: SoftwareMachineKey(), certificateStore: certStore,
            redeemerTokenStore: redeemerStore)

        #expect(transport.served() == false)
    }

    @Test func servedIsTrueOnceARedeemerFileIsPlacedAtTheRightCustody() throws {
        let dir = makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let (certStore, redeemerStore) = makeStores(dir: dir)
        let transport = CertificateGatedCardTransport(
            config: makeConfig(), machineKey: SoftwareMachineKey(), certificateStore: certStore,
            redeemerTokenStore: redeemerStore)

        #expect(transport.served() == false)

        try redeemerStore.prepareForCreate()
        try redeemerStore.write(Data("fixture-redeemer-token".utf8))

        #expect(transport.served() == true)
    }

    @Test func servedIsFalseWhenTheRedeemerFileFailsCustodyChecks() throws {
        let dir = makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let (certStore, redeemerStore) = makeStores(dir: dir)
        try redeemerStore.prepareForCreate()
        try redeemerStore.write(Data("fixture-redeemer-token".utf8))
        try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: redeemerStore.fileURL.path)
        let transport = CertificateGatedCardTransport(
            config: makeConfig(), machineKey: SoftwareMachineKey(), certificateStore: certStore,
            redeemerTokenStore: redeemerStore)

        #expect(transport.served() == false)
    }

    // MARK: - redeem()/revoke() never reach the network without both files

    @Test func redeemNeverContactsTheNetworkWhenNoCertificateHasBeenAdopted() throws {
        let dir = makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let (certStore, redeemerStore) = makeStores(dir: dir)
        try redeemerStore.prepareForCreate()
        try redeemerStore.write(Data("fixture-redeemer-token".utf8))
        let recorder = RecordingCardTransport(redeemOutcome: .issued(cardSecret: "card.x", cardID: "c1", protocolVersion: 1, entity: nil, grant: [:]))
        let transport = CertificateGatedCardTransport(
            config: makeConfig(), machineKey: SoftwareMachineKey(), certificateStore: certStore,
            redeemerTokenStore: redeemerStore, makeClient: { _, _ in recorder })

        let outcome = transport.redeem(slipID: "slip-1", entity: nil)

        guard case .transportError = outcome else {
            Issue.record("expected .transportError, got \(outcome)")
            return
        }
        #expect(recorder.redeemCallCount == 0)
    }

    @Test func redeemNeverContactsTheNetworkWhenNoRedeemerIsInstalled() throws {
        let dir = makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let (certStore, redeemerStore) = makeStores(dir: dir)
        try certStore.prepareForCreate()
        try certStore.write(Data("-----BEGIN CERTIFICATE-----\nnot real\n-----END CERTIFICATE-----\n".utf8))
        let recorder = RecordingCardTransport(redeemOutcome: .issued(cardSecret: "card.x", cardID: "c1", protocolVersion: 1, entity: nil, grant: [:]))
        let transport = CertificateGatedCardTransport(
            config: makeConfig(), machineKey: SoftwareMachineKey(), certificateStore: certStore,
            redeemerTokenStore: redeemerStore, makeClient: { _, _ in recorder })

        let outcome = transport.redeem(slipID: "slip-1", entity: nil)

        guard case .transportError = outcome else {
            Issue.record("expected .transportError, got \(outcome)")
            return
        }
        #expect(recorder.redeemCallCount == 0)
    }

    /// Once both files are placed, the very next call reads them — no
    /// restart, and no second instance of this transport needed.
    @Test func redeemReadsAnAdoptedCertificateAndRedeemerOnTheNextCallWithNoRestart() throws {
        let dir = makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let (certStore, redeemerStore) = makeStores(dir: dir)
        let recorder = RecordingCardTransport(redeemOutcome: .issued(cardSecret: "card.x", cardID: "c1", protocolVersion: 1, entity: nil, grant: [:]))
        let transport = CertificateGatedCardTransport(
            config: makeConfig(), machineKey: SoftwareMachineKey(), certificateStore: certStore,
            redeemerTokenStore: redeemerStore, makeClient: { _, _ in recorder })

        let before = transport.redeem(slipID: "slip-1", entity: nil)
        guard case .transportError = before else {
            Issue.record("expected .transportError before custody exists, got \(before)")
            return
        }

        try certStore.prepareForCreate()
        try certStore.write(Data("-----BEGIN CERTIFICATE-----\nnot real\n-----END CERTIFICATE-----\n".utf8))
        try redeemerStore.prepareForCreate()
        try redeemerStore.write(Data("fixture-redeemer-token".utf8))

        let after = transport.redeem(slipID: "slip-1", entity: nil)
        guard case .issued(let cardSecret, _, _, _, _) = after else {
            Issue.record("expected .issued after custody exists, got \(after)")
            return
        }
        #expect(cardSecret == "card.x")
        #expect(recorder.redeemCallCount == 1)
    }

    @Test func revokeNeverContactsTheNetworkWhenNoRedeemerIsInstalled() throws {
        let dir = makeTempDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }
        let (certStore, redeemerStore) = makeStores(dir: dir)
        try certStore.prepareForCreate()
        try certStore.write(Data("-----BEGIN CERTIFICATE-----\nnot real\n-----END CERTIFICATE-----\n".utf8))
        let recorder = RecordingCardTransport(redeemOutcome: .refused(reason: "unused"))
        let transport = CertificateGatedCardTransport(
            config: makeConfig(), machineKey: SoftwareMachineKey(), certificateStore: certStore,
            redeemerTokenStore: redeemerStore, makeClient: { _, _ in recorder })

        let outcome = transport.revoke(cardID: "card-1", reason: "test")

        guard case .transportError = outcome else {
            Issue.record("expected .transportError, got \(outcome)")
            return
        }
        #expect(recorder.revokeCallCount == 0)
    }
}
