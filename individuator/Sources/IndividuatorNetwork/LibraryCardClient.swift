import Foundation
import IndividuatorCore

/// One `POST /tokens/redeem` attempt's outcome (library-protocol contract
/// §7, §2.7). `issued`'s `grant` is the call slip's fields exactly as the
/// Library served them (persona, docs, budget, limits — §7) — this client
/// gives it no shape of its own and passes it through as whatever JSON
/// value the Library sent, `grant: Any` rather than a typed struct, because
/// nothing on this side of the wire interprets it; the register socket's
/// `redeem_card` reply hands it straight to the harness unchanged.
///
/// `.entityMissingInCard` is §2.7's own named refusal: "a Library that
/// predates this section... serves no `entity` field, so an Individuator
/// that sends `entity` must refuse a redemption answer whose card lacks
/// the field" — the `entity` KEY is absent from the answer entirely. A
/// key present with a JSON `null` is a card with no entity (§2.7: "the
/// card gains `entity`, `null` when that credential had none") and is
/// issued, not refused.
///
/// `.entityMissingInCard` is distinct from `.refused`, which carries
/// whatever reason the Library itself returned (`entity_mismatch`
/// included) — this case is the one the DAEMON decides locally, from a
/// 200 response the Library considers successful.
public enum LibraryRedeemOutcome {
    case issued(cardSecret: String, cardID: String, protocolVersion: Int, entity: String?, grant: Any)
    case entityMissingInCard(cardID: String)
    case refused(reason: String)
    /// `cardID` is set when the 200 answer that failed this check also
    /// carried a parseable, non-empty `card_id` — the Library issued a card
    /// before this client found the rest of the answer unusable, and the
    /// caller (`RegisterRequestHandler.handleRedeemCard`) revokes it rather
    /// than answering `refused` and leaving a live card nobody holds. `nil`
    /// when `card_id` itself is what is missing or unparseable, since there
    /// is then no card to revoke.
    case malformedResponse(detail: String, cardID: String? = nil)
    case serverCertificateRefused(BosunServerRefusalReason)
    case transportError(detail: String)
}

/// One `POST /tokens/revoke` attempt's outcome (§2.6).
public enum LibraryRevokeOutcome {
    case revoked
    case refused(reason: String)
    case malformedResponse(detail: String)
    case serverCertificateRefused(BosunServerRefusalReason)
    case transportError(detail: String)
}

/// The raw network half of a card redemption/revocation — real networking
/// in `LibraryCardClient`, a scripted fake in its own tests. Narrower than
/// `LibraryCardTransport` (`RegisterRequestHandler.swift`): this protocol
/// never answers "is a redeemer installed", because a client that already
/// has a certificate and a token to present has nothing to say about that;
/// `CertificateGatedCardTransport` is what adds that question.
public protocol LibraryCardNetworkTransport {
    func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome
    func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome
}

/// The Individuator's own mutual-TLS client for `POST /tokens/redeem` and
/// `POST /tokens/revoke` (E15·2 slice S3; library-protocol contract §2.1,
/// §2.6, §2.7, §7). One call is one TCP connection, one TLS 1.3 handshake,
/// one request, and one response, the identical shape every other client
/// in this package already uses for a Keel destination.
///
/// Reuses `ForwardingUpstreamClient` completely unchanged for the
/// connection itself — the daemon dialling the Library directly for its
/// own redemption call is the same mutual-TLS setup, against the same
/// `config.libraryAddress`, that the forwarding endpoint already uses for
/// a `.library`-destined allowlisted route (`ForwardingUpstreamClient`'s
/// own doc comment: "both Keel destinations... present the same host's
/// server certificate"). This client only builds the request bytes
/// (`POST /tokens/redeem`/`POST /tokens/revoke`, `Authorization: Bearer
/// <redeemerToken>`, `Library-Protocol: 1`, a JSON body) and parses the
/// response `ForwardingUpstreamClient` already reassembled in full.
public struct LibraryCardClient: LibraryCardNetworkTransport {
    public let config: IndividuatorRootConfig
    public let machineKey: any MachineKey
    public let clientCertificatePEM: String
    public let redeemerToken: String
    public let connectTimeoutSeconds: Int64
    public let responseTimeoutSeconds: Int64

    /// The connection this client forwards its request bytes over — the
    /// real `ForwardingUpstreamClient` by default, a scripted fake in this
    /// type's own tests, the same seam `CertificateGatedForwardingTransport`
    /// already uses `ForwardingUpstreamClient` through.
    private let upstream: ForwardingUpstreamTransport

    public init(
        config: IndividuatorRootConfig, machineKey: any MachineKey, clientCertificatePEM: String,
        redeemerToken: String, connectTimeoutSeconds: Int64 = 10, responseTimeoutSeconds: Int64 = 30
    ) {
        self.config = config
        self.machineKey = machineKey
        self.clientCertificatePEM = clientCertificatePEM
        self.redeemerToken = redeemerToken
        self.connectTimeoutSeconds = connectTimeoutSeconds
        self.responseTimeoutSeconds = responseTimeoutSeconds
        self.upstream = ForwardingUpstreamClient(
            config: config, machineKey: machineKey, clientCertificatePEM: clientCertificatePEM,
            connectTimeoutSeconds: connectTimeoutSeconds, responseTimeoutSeconds: responseTimeoutSeconds)
    }

    /// Exposed so a test can substitute a scripted `ForwardingUpstreamTransport`
    /// in place of real networking — the same seam `CertificateGatedForwardingTransport`
    /// would need if it ever took one, but here it is the primary way this
    /// type's own tests exercise request-building and response-parsing in
    /// isolation from a real TLS handshake.
    init(
        config: IndividuatorRootConfig, machineKey: any MachineKey, clientCertificatePEM: String,
        redeemerToken: String, connectTimeoutSeconds: Int64 = 10, responseTimeoutSeconds: Int64 = 30,
        upstream: ForwardingUpstreamTransport
    ) {
        self.config = config
        self.machineKey = machineKey
        self.clientCertificatePEM = clientCertificatePEM
        self.redeemerToken = redeemerToken
        self.connectTimeoutSeconds = connectTimeoutSeconds
        self.responseTimeoutSeconds = responseTimeoutSeconds
        self.upstream = upstream
    }

    /// Redeems one call slip. `entity` is the requesting peer's entity,
    /// resolved by `RegisterRequestHandler` from the root-owned account map
    /// — NEVER from anything a caller of this function supplies as a
    /// stand-in for that resolution (library-protocol §2.7: "never from
    /// the peer"). Sent on the request only when non-`nil`; for a `nil`
    /// entity the request carries no `entity` field at all, which §2.7
    /// says the Library ignores for a slip that itself carries none.
    ///
    /// Exactly one attempt. There is no retry loop here, unlike
    /// `RegistrationReattempt`'s single retry on `session_machine_mismatch`:
    /// §2.7 requires that an `entity_mismatch` refusal is reported once and
    /// never retried with another value, and the simplest way this client
    /// satisfies that is to never retry a redemption at all.
    public func redeem(slipID: String, entity: String?) -> LibraryRedeemOutcome {
        guard let libraryAddress = config.libraryAddress else {
            return .transportError(detail: "no library_address is configured")
        }
        var bodyObject: [String: Any] = ["slip_id": slipID]
        if let entity {
            bodyObject["entity"] = entity
        }
        guard let requestBytes = Self.buildRequestBytes(
            path: "/tokens/redeem", bodyObject: bodyObject, redeemerToken: redeemerToken, address: libraryAddress)
        else {
            return .transportError(detail: "could not encode the redeem request body")
        }
        switch upstream.forward(address: libraryAddress, requestBytes: requestBytes) {
        case .responded(let statusCode, let responseBytes):
            return Self.parseRedeemResponse(statusCode: statusCode, responseBytes: responseBytes, entitySent: entity)
        case .serverCertificateRefused(let reason):
            return .serverCertificateRefused(reason)
        case .transportError(let detail):
            return .transportError(detail: detail)
        }
    }

    /// Revokes one card. Exactly one attempt, same as `redeem` — `end_run_cards`'s
    /// own caller treats this as best-effort and drops the card's secret
    /// from `CardTable` regardless of the outcome, so a retry here would
    /// only delay that drop for no benefit.
    public func revoke(cardID: String, reason: String) -> LibraryRevokeOutcome {
        guard let libraryAddress = config.libraryAddress else {
            return .transportError(detail: "no library_address is configured")
        }
        let bodyObject: [String: Any] = ["card_id": cardID, "reason": reason]
        guard let requestBytes = Self.buildRequestBytes(
            path: "/tokens/revoke", bodyObject: bodyObject, redeemerToken: redeemerToken, address: libraryAddress)
        else {
            return .transportError(detail: "could not encode the revoke request body")
        }
        switch upstream.forward(address: libraryAddress, requestBytes: requestBytes) {
        case .responded(let statusCode, let responseBytes):
            return Self.parseRevokeResponse(statusCode: statusCode, responseBytes: responseBytes)
        case .serverCertificateRefused(let reason):
            return .serverCertificateRefused(reason)
        case .transportError(let detail):
            return .transportError(detail: detail)
        }
    }

    /// Builds one `POST` request's raw bytes: `Authorization: Bearer
    /// <redeemerToken>` (never logged — see `ForwardingLog`'s own scope,
    /// which this call never passes through) and `Library-Protocol: 1`
    /// (contract §1: "every request carries `Library-Protocol: 1` as a
    /// header"), alongside the JSON body. `Host` names only the address's
    /// hostname, never its port, matching every other client in this
    /// package (`BosunRegistrationClient.performRegistration`).
    private static func buildRequestBytes(
        path: String, bodyObject: [String: Any], redeemerToken: String, address: String
    ) -> [UInt8]? {
        guard let bodyData = try? JSONSerialization.data(withJSONObject: bodyObject) else { return nil }
        guard let (host, _) = try? BosunRegistrationClient.parseAddress(address) else { return nil }
        var bytes = Array("POST \(path) HTTP/1.1\r\n".utf8)
        bytes.append(contentsOf: Array("Host: \(host)\r\n".utf8))
        bytes.append(contentsOf: Array("Authorization: Bearer \(redeemerToken)\r\n".utf8))
        bytes.append(contentsOf: Array("Library-Protocol: 1\r\n".utf8))
        bytes.append(contentsOf: Array("Content-Type: application/json\r\n".utf8))
        bytes.append(contentsOf: Array("Content-Length: \(bodyData.count)\r\n".utf8))
        bytes.append(contentsOf: Array("Connection: close\r\n\r\n".utf8))
        bytes.append(contentsOf: [UInt8](bodyData))
        return bytes
    }

    /// Splits `ForwardingUpstreamClient`'s already-fully-reassembled raw
    /// response into its JSON body, never trusting the body to be present
    /// or well-formed — this is still an external service's reply.
    private static func parseJSONBody(_ responseBytes: [UInt8]) -> [String: Any]? {
        guard let text = String(bytes: responseBytes, encoding: .utf8),
              let headerEnd = text.range(of: "\r\n\r\n")
        else { return nil }
        let bodyText = String(text[headerEnd.upperBound...])
        guard let bodyData = bodyText.data(using: .utf8),
              let parsed = try? JSONSerialization.jsonObject(with: bodyData) as? [String: Any]
        else { return nil }
        return parsed
    }

    /// Reads whichever of the Library's two refusal-text fields is present
    /// (§8's `error`, or the more specific `reason` §2.7's `entity_mismatch`
    /// refusal and others add alongside it), falling back to a generic
    /// label only when the Library's own body carries neither.
    private static func refusalReason(from body: [String: Any]) -> String {
        (body["reason"] as? String) ?? (body["error"] as? String) ?? "library_refused"
    }

    /// Maps one `POST /tokens/redeem` response to an outcome. A 200 answer
    /// must carry `card_secret`, `card_id` and `protocol_version` — a
    /// missing `protocol_version` is refused here by name
    /// (platform/specs/library-card-client-plan's 2026-11-09 revision: "it
    /// refuses an answer with no `protocol_version`"), never treated as the
    /// slip's OWN absence of a version. `card_id` is read first, before
    /// either other check, so a 200 answer that fails on `card_secret` or
    /// `protocol_version` still names the card it issued (the Steward's
    /// 2026-11-11 ruling on the production occurrence where
    /// `card_01M740T6DAZKJ90KPQMAFCVVXN` was orphaned this way) — the
    /// caller revokes it rather than leaving a live card nobody holds.
    /// `entitySent` is `entitySent` given to `redeem`, never re-derived from
    /// the response, since the whole point of `.entityMissingInCard` is
    /// comparing what THIS client sent against whether the card's answer
    /// carries the `entity` KEY at all — a present JSON `null` is a card
    /// with no entity and is issued with `entity: nil`; only an absent key
    /// is refused. A present value that is neither a string nor `null` is a
    /// malformed answer, refused and named for the caller to revoke.
    private static func parseRedeemResponse(
        statusCode: Int, responseBytes: [UInt8], entitySent: String?
    ) -> LibraryRedeemOutcome {
        guard let body = parseJSONBody(responseBytes) else {
            return .malformedResponse(detail: "response body is not a JSON object")
        }
        guard statusCode == 200 else {
            return .refused(reason: refusalReason(from: body))
        }
        guard let cardID = body["card_id"] as? String, !cardID.isEmpty else {
            return .malformedResponse(detail: "200 response is missing card_id")
        }
        guard let cardSecret = body["card_secret"] as? String, !cardSecret.isEmpty else {
            return .malformedResponse(detail: "200 response is missing card_secret", cardID: cardID)
        }
        guard let protocolVersion = parseProtocolVersion(body["protocol_version"]) else {
            return .malformedResponse(detail: "200 response has a missing or non-integer protocol_version", cardID: cardID)
        }
        var returnedEntity: String?
        if let entityValue = body["entity"] {
            if entityValue is NSNull {
                returnedEntity = nil
            } else if let stringValue = entityValue as? String {
                returnedEntity = stringValue
            } else {
                return .malformedResponse(detail: "200 response has a non-string, non-null entity", cardID: cardID)
            }
        } else if entitySent != nil {
            return .entityMissingInCard(cardID: cardID)
        }
        return .issued(
            cardSecret: cardSecret, cardID: cardID, protocolVersion: protocolVersion, entity: returnedEntity,
            grant: body["grant"] ?? NSNull())
    }

    /// `protocol_version` is a JSON integer on the wire (the Steward's
    /// 2026-11-11 ruling: "The Library has served an integer since
    /// redemption existed... The client conforms."). Refuses a missing
    /// value, a JSON string or boolean, and a non-integral number (`1.5`) —
    /// `NSNumber(value: true) as? Int` would otherwise succeed and yield
    /// `1`, so a `CFBoolean` is rejected by its own type before any numeric
    /// value is read off it.
    private static func parseProtocolVersion(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber else { return nil }
        guard CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
        let doubleValue = number.doubleValue
        guard doubleValue == doubleValue.rounded(.towardZero) else { return nil }
        return number.intValue
    }

    /// A 200 answer with `revoked: true` (library-protocol contract §2.6 —
    /// set whether this call just revoked the card or found it already
    /// `already_revoked: true`) and a 404 both mean the Library holds no
    /// row that still needs revoking: §2.6's status table names 404 "no
    /// such card, or a card of a product outside the caller's scope",
    /// and either way there is nothing left to revoke. The pending-
    /// revocation retry this outcome feeds (`RegisterRequestHandler.
    /// handleEndRunCards`) must stop retrying such a card, not hold it
    /// forever waiting for a confirmation the Library will never have
    /// occasion to send again.
    private static func parseRevokeResponse(statusCode: Int, responseBytes: [UInt8]) -> LibraryRevokeOutcome {
        guard let body = parseJSONBody(responseBytes) else {
            return .malformedResponse(detail: "response body is not a JSON object")
        }
        if statusCode == 200, body["revoked"] as? Bool == true {
            return .revoked
        }
        if statusCode == 404 {
            return .revoked
        }
        return .refused(reason: refusalReason(from: body))
    }
}
