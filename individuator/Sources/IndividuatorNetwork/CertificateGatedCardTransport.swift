import Foundation
import IndividuatorCore

/// The transport `RegisterRequestHandler` asks about cards: whether this
/// machine currently serves them, and the redeem/revoke calls themselves —
/// real networking, gated on custody, in `CertificateGatedCardTransport`;
/// a scripted fake in `RegisterRequestHandler`'s own tests.
public protocol LibraryCardTransport {
    func served() -> Bool
    func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome
    func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome
}

/// Wraps `LibraryCardClient` the same way `CertificateGatedAuthorizationTransport`
/// wraps `BosunAuthorizationClient`: reads the machine certificate AND the
/// root-held redeemer credential fresh on every `redeem`/`revoke` call,
/// never once at daemon startup, so installing or rotating either takes
/// effect on the very next call with no daemon restart.
///
/// `served()` answers the one question `card_status` asks, without ever
/// making a network call: whether a redeemer credential is currently
/// readable at the expected custody. `platform/specs/library-card-client-plan`
/// PR 2's own test list names this by name — "a missing redeemer reads
/// `served: false`" — and nothing about the certificate or the Library's
/// own reachability changes that answer: a redeemer file is what
/// `bin/install-individuator --library-redeemer-token-file` writes, and
/// its absence is the one fact this machine can know about card service
/// without asking anything else.
public struct CertificateGatedCardTransport: LibraryCardTransport {
    public let config: IndividuatorRootConfig
    public let machineKey: any MachineKey
    public let certificateStore: KeyFileStore
    public let redeemerTokenStore: KeyFileStore
    public let connectTimeoutSeconds: Int64
    public let responseTimeoutSeconds: Int64

    /// Builds the inner transport `redeem`/`revoke` relay to, given the
    /// certificate PEM and redeemer token just read fresh from their
    /// stores — the real `LibraryCardClient` by default, a scripted fake
    /// in this type's own tests, the identical seam
    /// `CertificateGatedAuthorizationTransport.makeClient` already uses.
    let makeClient: (String, String) -> LibraryCardNetworkTransport

    public init(
        config: IndividuatorRootConfig, machineKey: any MachineKey, certificateStore: KeyFileStore,
        redeemerTokenStore: KeyFileStore, connectTimeoutSeconds: Int64 = 10, responseTimeoutSeconds: Int64 = 30
    ) {
        self.config = config
        self.machineKey = machineKey
        self.certificateStore = certificateStore
        self.redeemerTokenStore = redeemerTokenStore
        self.connectTimeoutSeconds = connectTimeoutSeconds
        self.responseTimeoutSeconds = responseTimeoutSeconds
        self.makeClient = { certificatePEM, redeemerToken in
            LibraryCardClient(
                config: config, machineKey: machineKey, clientCertificatePEM: certificatePEM,
                redeemerToken: redeemerToken, connectTimeoutSeconds: connectTimeoutSeconds,
                responseTimeoutSeconds: responseTimeoutSeconds)
        }
    }

    init(
        config: IndividuatorRootConfig, machineKey: any MachineKey, certificateStore: KeyFileStore,
        redeemerTokenStore: KeyFileStore, connectTimeoutSeconds: Int64 = 10, responseTimeoutSeconds: Int64 = 30,
        makeClient: @escaping (String, String) -> LibraryCardNetworkTransport
    ) {
        self.config = config
        self.machineKey = machineKey
        self.certificateStore = certificateStore
        self.redeemerTokenStore = redeemerTokenStore
        self.connectTimeoutSeconds = connectTimeoutSeconds
        self.responseTimeoutSeconds = responseTimeoutSeconds
        self.makeClient = makeClient
    }

    public func served() -> Bool {
        (try? redeemerTokenStore.validateFile()) != nil
    }

    public func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome {
        guard let certificatePEM = try? loadCertificatePEM(), let redeemerToken = try? loadRedeemerToken() else {
            return .transportError(detail: "certificate_or_redeemer_missing")
        }
        return makeClient(certificatePEM, redeemerToken).redeem(slipID: slipID, entity: entity)
    }

    public func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome {
        guard let certificatePEM = try? loadCertificatePEM(), let redeemerToken = try? loadRedeemerToken() else {
            return .transportError(detail: "certificate_or_redeemer_missing")
        }
        return makeClient(certificatePEM, redeemerToken).revoke(cardID: cardID, reason: reason)
    }

    private func loadCertificatePEM() throws -> String {
        try certificateStore.validateFile()
        return try String(contentsOf: certificateStore.fileURL, encoding: .utf8)
    }

    private func loadRedeemerToken() throws -> String {
        try redeemerTokenStore.validateFile()
        let raw = try String(contentsOf: redeemerTokenStore.fileURL, encoding: .utf8)
        return raw.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}
