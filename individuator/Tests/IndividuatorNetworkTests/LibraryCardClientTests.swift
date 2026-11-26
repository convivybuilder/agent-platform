import Foundation
import Testing
@testable import IndividuatorCore
@testable import IndividuatorNetwork

/// `LibraryCardClient` (E15·2 slice S3; library-protocol contract §2.7,
/// §7): request-building and response-parsing for `POST /tokens/redeem`
/// and `POST /tokens/revoke`, exercised entirely against a scripted
/// `ForwardingUpstreamTransport` — never a real TLS handshake, the same
/// seam `CertificateGatedForwardingTransport` is built on.
@Suite struct LibraryCardClientTests {
    private final class RecordingUpstreamTransport: ForwardingUpstreamTransport {
        private(set) var calls: [(address: String, requestBytes: [UInt8])] = []
        let outcome: ForwardingUpstreamOutcome
        init(outcome: ForwardingUpstreamOutcome) { self.outcome = outcome }
        func forward(address: String, requestBytes: [UInt8]) -> ForwardingUpstreamOutcome {
            calls.append((address, requestBytes))
            return outcome
        }
    }

    private func makeConfig(libraryAddress: String? = "127.0.0.1:9443") -> IndividuatorRootConfig {
        IndividuatorRootConfig(
            bosunHost: "bosun-test", bosunURIName: "convivy://machine/bosun-test",
            bosunAddress: "127.0.0.1:1", rootCAPath: "/dev/null",
            admittedAccounts: [AdmittedAccount(uid: getuid(), account: "operator")],
            libraryAddress: libraryAddress)
    }

    private func makeClient(
        outcome: ForwardingUpstreamOutcome, redeemerToken: String = "fixture-redeemer-token"
    ) -> (client: LibraryCardClient, upstream: RecordingUpstreamTransport) {
        let upstream = RecordingUpstreamTransport(outcome: outcome)
        let client = LibraryCardClient(
            config: makeConfig(), machineKey: SoftwareMachineKey(), clientCertificatePEM: "fixture-cert",
            redeemerToken: redeemerToken, upstream: upstream)
        return (client, upstream)
    }

    private func httpResponse(statusCode: Int, bodyObject: [String: Any]) -> [UInt8] {
        let bodyData = try! JSONSerialization.data(withJSONObject: bodyObject)
        var text = "HTTP/1.1 \(statusCode) X\r\nContent-Type: application/json\r\n"
        text += "Content-Length: \(bodyData.count)\r\n\r\n"
        return Array(text.utf8) + Array(bodyData)
    }

    private func requestText(_ bytes: [UInt8]) -> String {
        String(decoding: bytes, as: UTF8.self)
    }

    // MARK: - Request building

    @Test func redeemSendsTheSlipIDAndTheGivenEntityWithTheRedeemerAsBearerCredential() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: ["card_secret": "card.sec", "card_id": "c1", "protocol_version": 1, "entity": "acme", "grant": [:]]))
        let (client, upstream) = makeClient(outcome: outcome, redeemerToken: "the-redeemer-token")

        _ = client.redeem(slipID: "slip-123", entity: "acme")

        #expect(upstream.calls.count == 1)
        let text = requestText(upstream.calls[0].requestBytes)
        #expect(text.hasPrefix("POST /tokens/redeem HTTP/1.1\r\n"))
        #expect(text.contains("Authorization: Bearer the-redeemer-token\r\n"))
        #expect(text.contains("Library-Protocol: 1\r\n"))
        #expect(text.contains("\"slip_id\":\"slip-123\"") || text.contains("\"slip_id\" : \"slip-123\"") || text.contains("slip-123"))
        #expect(text.contains("acme"))
    }

    /// §2.7's own named case: a slip with no entity redeems the same way
    /// whether or not THIS client sends the field — here, the peer has no
    /// entity, so `redeem` is called with `entity: nil` and the request
    /// carries no `entity` key at all.
    @Test func redeemOmitsTheEntityFieldEntirelyWhenGivenNone() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: ["card_secret": "card.sec", "card_id": "c1", "protocol_version": 1, "grant": [:]]))
        let (client, upstream) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-no-entity", entity: nil)

        let text = requestText(upstream.calls[0].requestBytes)
        #expect(!text.contains("\"entity\""))
        guard case .issued(let cardSecret, let cardID, let protocolVersion, let entity, _) = result else {
            Issue.record("expected .issued, got \(result)")
            return
        }
        #expect(cardSecret == "card.sec")
        #expect(cardID == "c1")
        #expect(protocolVersion == 1)
        #expect(entity == nil)
    }

    @Test func revokeSendsTheCardIDAndReasonWithTheRedeemerAsBearerCredential() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200, responseBytes: httpResponse(statusCode: 200, bodyObject: ["revoked": true, "already_revoked": false]))
        let (client, upstream) = makeClient(outcome: outcome, redeemerToken: "the-redeemer-token")

        let result = client.revoke(cardID: "card-7", reason: "run_ended:0")

        #expect(upstream.calls.count == 1)
        let text = requestText(upstream.calls[0].requestBytes)
        #expect(text.hasPrefix("POST /tokens/revoke HTTP/1.1\r\n"))
        #expect(text.contains("Authorization: Bearer the-redeemer-token\r\n"))
        #expect(text.contains("card-7"))
        #expect(text.contains("run_ended:0"))
        guard case .revoked = result else {
            Issue.record("expected .revoked, got \(result)")
            return
        }
    }

    // MARK: - §2.7's named refusal cases

    /// "refuses an answer with no `protocol_version`" (the 2026-11-09
    /// revision of platform/specs/library-card-client-plan). `card_id` is
    /// present and parseable, so the refusal carries it for the caller to
    /// revoke.
    @Test func redeemRefusesA200AnswerWithNoProtocolVersion() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(statusCode: 200, bodyObject: ["card_secret": "card.sec", "card_id": "c1", "grant": [:]]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: nil)

        guard case .malformedResponse(_, let cardID) = result else {
            Issue.record("expected .malformedResponse, got \(result)")
            return
        }
        #expect(cardID == "c1")
    }

    /// The production occurrence of 2026-11-11T00:41Z: the Library sends
    /// `protocol_version` as a JSON integer, and a client that reads it
    /// `as? String` refuses every real redemption. `card_id` is still
    /// present and parseable, so the refusal carries it.
    @Test func redeemRefusesA200AnswerWhoseProtocolVersionIsAString() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: ["card_secret": "card.sec", "card_id": "c1", "protocol_version": "1", "grant": [:]]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: nil)

        guard case .malformedResponse(_, let cardID) = result else {
            Issue.record("expected .malformedResponse, got \(result)")
            return
        }
        #expect(cardID == "c1")
    }

    /// `NSNumber(value: true) as? Int` succeeds and yields `1`, so a
    /// boolean `protocol_version` must be refused by its own CFBoolean type
    /// before any numeric value is read off it.
    @Test func redeemRefusesA200AnswerWhoseProtocolVersionIsABoolean() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: ["card_secret": "card.sec", "card_id": "c1", "protocol_version": true, "grant": [:]]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: nil)

        guard case .malformedResponse(_, let cardID) = result else {
            Issue.record("expected .malformedResponse, got \(result)")
            return
        }
        #expect(cardID == "c1")
    }

    /// A non-integral `protocol_version` (`1.5`) is refused rather than
    /// truncated.
    @Test func redeemRefusesA200AnswerWhoseProtocolVersionIsNonIntegral() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: ["card_secret": "card.sec", "card_id": "c1", "protocol_version": 1.5, "grant": [:]]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: nil)

        guard case .malformedResponse(_, let cardID) = result else {
            Issue.record("expected .malformedResponse, got \(result)")
            return
        }
        #expect(cardID == "c1")
    }

    /// The Library's real `POST /tokens/redeem` answer shape (library-
    /// protocol contract §7): `card_id`, `card_secret`, `entity` and
    /// `protocol_version` at the top level with `protocol_version` the
    /// JSON integer `1`, and `grant` carrying the call slip's own fields
    /// (§7: `slip_id`, `persona_md`, `persona_resolved`,
    /// `persona_unresolved_reason`, `docs`, `bundle`, `model`, `budget`,
    /// `limits`). Issues a card and hands back an `Int` `protocolVersion`.
    @Test func redeemSucceedsOnTheLibrarysRealResponseShapeAndYieldsAnIntegerProtocolVersion() {
        let grant: [String: Any] = [
            "slip_id": "slip-shape-1",
            "persona_md": "# synthetic persona\n",
            "persona_resolved": true,
            "persona_unresolved_reason": NSNull(),
            "docs": [["id": "doc-synthetic-1", "body_sha256": "deadbeef"]],
            "bundle": "bundle-synthetic",
            "model": "model-synthetic",
            "budget": ["cap_usd": 5.0],
            "limits": ["max_turns": 40],
        ]
        let bodyObject: [String: Any] = [
            "card_id": "card-synthetic-shape-1", "card_secret": "card.synthetic-secret",
            "protocol_version": 1, "entity": "acme", "grant": grant,
        ]
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200, responseBytes: httpResponse(statusCode: 200, bodyObject: bodyObject))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-shape-1", entity: "acme")

        guard case .issued(let cardSecret, let cardID, let protocolVersion, let entity, let returnedGrant) = result else {
            Issue.record("expected .issued, got \(result)")
            return
        }
        #expect(cardSecret == "card.synthetic-secret")
        #expect(cardID == "card-synthetic-shape-1")
        #expect(protocolVersion == 1)
        #expect(entity == "acme")
        #expect((returnedGrant as? [String: Any])?["slip_id"] as? String == "slip-shape-1")
    }

    /// "refuses a 200 whose card lacks `entity` when `entity` was sent".
    @Test func redeemRefusesA200AnswerWhoseCardLacksEntityWhenEntityWasSent() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200, bodyObject: ["card_secret": "card.sec", "card_id": "c-missing-entity", "protocol_version": 1, "grant": [:]]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: "acme")

        guard case .entityMissingInCard(let cardID) = result else {
            Issue.record("expected .entityMissingInCard, got \(result)")
            return
        }
        #expect(cardID == "c-missing-entity")
    }

    /// The production occurrence of 2026-11-11: a slip minted under a
    /// fleet-wide credential whose `GET /whoami` answers `entity: null`
    /// reaches `POST /tokens/redeem` with a card whose `entity` KEY is
    /// present and carries JSON `null` (§2.7: "the card gains `entity`,
    /// `null` when that credential had none"), never an absent key. That is
    /// a card with no entity, not a card lacking the field, so it is
    /// issued rather than refused.
    @Test func redeemIssuesACardWithNilEntityWhenTheAnswerCarriesEntityAsJSONNull() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: [
                    "card_secret": "card.sec", "card_id": "c-null-entity", "protocol_version": 1,
                    "entity": NSNull(), "grant": [:],
                ]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: "acme")

        guard case .issued(let cardSecret, let cardID, let protocolVersion, let entity, _) = result else {
            Issue.record("expected .issued, got \(result)")
            return
        }
        #expect(cardSecret == "card.sec")
        #expect(cardID == "c-null-entity")
        #expect(protocolVersion == 1)
        #expect(entity == nil)
    }

    /// A card whose `entity` key is present but holds neither a string nor
    /// `null` is a malformed answer, not a missing-entity refusal — refused
    /// by name, with `card_id` carried so the caller revokes it, the same
    /// discipline the other malformed-response cases above follow.
    @Test func redeemRefusesA200AnswerWhoseEntityIsNeitherStringNorNull() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: [
                    "card_secret": "card.sec", "card_id": "c-bad-entity", "protocol_version": 1,
                    "entity": 7, "grant": [:],
                ]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: "acme")

        guard case .malformedResponse(_, let cardID) = result else {
            Issue.record("expected .malformedResponse, got \(result)")
            return
        }
        #expect(cardID == "c-bad-entity")
    }

    /// The companion half of the JSON-`null` case above: a slip with no
    /// entity still redeems when the card answers `"entity": null` too —
    /// §2.7: "for a slip with no entity, `entity` is ignored".
    @Test func redeemSucceedsWhenNoEntityWasSentAndTheAnswerCarriesEntityAsJSONNull() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200,
                bodyObject: ["card_secret": "card.sec", "card_id": "c1", "protocol_version": 1, "entity": NSNull(), "grant": [:]]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: nil)

        guard case .issued = result else {
            Issue.record("expected .issued, got \(result)")
            return
        }
    }

    /// A slip with no entity redeems successfully even when this client
    /// sends no `entity` of its own and the card answers with none either
    /// — the companion half of the case above (§2.7: "for a slip with no
    /// entity, `entity` is ignored").
    @Test func redeemSucceedsWhenNeitherTheRequestNorTheCardNamesAnEntity() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200, bodyObject: ["card_secret": "card.sec", "card_id": "c1", "protocol_version": 1, "grant": [:]]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: nil)

        guard case .issued = result else {
            Issue.record("expected .issued, got \(result)")
            return
        }
    }

    /// "reports `entity_mismatch` once and never retries with another
    /// value": the Library's 403 reason is forwarded verbatim, and exactly
    /// one request is made for the call.
    @Test func redeemReportsEntityMismatchOnceWithNoRetry() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 403,
            responseBytes: httpResponse(
                statusCode: 403, bodyObject: ["error": "the slip belongs to another entity", "reason": "entity_mismatch"]))
        let (client, upstream) = makeClient(outcome: outcome)

        let result = client.redeem(slipID: "slip-1", entity: "acme")

        guard case .refused(let reason) = result else {
            Issue.record("expected .refused, got \(result)")
            return
        }
        #expect(reason == "entity_mismatch")
        #expect(upstream.calls.count == 1)
    }

    @Test func redeemAnswersTransportErrorWhenNoLibraryAddressIsConfigured() {
        let upstream = RecordingUpstreamTransport(outcome: .transportError(detail: "unused"))
        let client = LibraryCardClient(
            config: makeConfig(libraryAddress: nil), machineKey: SoftwareMachineKey(),
            clientCertificatePEM: "fixture-cert", redeemerToken: "tok", upstream: upstream)

        let result = client.redeem(slipID: "slip-1", entity: nil)

        guard case .transportError = result else {
            Issue.record("expected .transportError, got \(result)")
            return
        }
        #expect(upstream.calls.isEmpty)
    }

    @Test func revokeReportsARefusalReasonOnANon200Answer() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 403, responseBytes: httpResponse(statusCode: 403, bodyObject: ["error": "the caller lacks token.revoke"]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.revoke(cardID: "card-missing", reason: "run_ended:0")

        guard case .refused(let reason) = result else {
            Issue.record("expected .refused, got \(result)")
            return
        }
        #expect(reason == "the caller lacks token.revoke")
    }

    /// library-protocol contract §2.6's status table: "404 | no such card,
    /// or a card of a product outside the caller's scope". A card already
    /// gone from the Library needs no further revocation — the pending-
    /// revocation retry this outcome feeds (`RegisterRequestHandler.
    /// handleEndRunCards`) must stop retrying it, the same as a 200
    /// `revoked: true` answer, never leave it pending forever because the
    /// Library no longer has a row to say "revoked" about.
    @Test func revokeTreatsA404AsConfirmedRevocation() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 404, responseBytes: httpResponse(statusCode: 404, bodyObject: ["error": "no such card"]))
        let (client, _) = makeClient(outcome: outcome)

        let result = client.revoke(cardID: "card-already-gone", reason: "run_ended:0")

        guard case .revoked = result else {
            Issue.record("expected .revoked, got \(result)")
            return
        }
    }

    // MARK: - No secret in the encoded request or in a malformed-response detail

    @Test func theRedeemerTokenNeverAppearsOutsideTheAuthorizationHeader() {
        let outcome = ForwardingUpstreamOutcome.responded(
            statusCode: 200,
            responseBytes: httpResponse(
                statusCode: 200, bodyObject: ["card_secret": "card.the-card-secret", "card_id": "c1", "protocol_version": 1, "grant": [:]]))
        let (client, upstream) = makeClient(outcome: outcome, redeemerToken: "super-secret-redeemer-token")

        let result = client.redeem(slipID: "slip-1", entity: nil)

        let text = requestText(upstream.calls[0].requestBytes)
        let occurrences = text.components(separatedBy: "super-secret-redeemer-token").count - 1
        #expect(occurrences == 1)

        guard case .issued(let cardSecret, _, _, _, _) = result else {
            Issue.record("expected .issued, got \(result)")
            return
        }
        #expect(cardSecret == "card.the-card-secret")
    }
}
