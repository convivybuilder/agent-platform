import Foundation
import Testing
@testable import IndividuatorDaemonCore

/// `KeelEnvelope` against the shared fixture set (CQ·688; platform/
/// contracts/deck-keel-wire, "A shared fixture set, owned here rather than
/// in either repo. One envelope per error kind plus one success"). Each
/// fixture is a hand-written JSON file under `Tests/fixtures/deck-keel-
/// wire/`; this suite proves the encoder emits exactly that structure for
/// the matching call, so a drift between this producer and the fixture set
/// fails here rather than only being discovered against a consumer.
struct KeelEnvelopeFixtureTests {
    private static let fixturesDirectory: URL = {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("fixtures/deck-keel-wire")
    }()

    private func loadFixture(_ name: String) throws -> NSDictionary {
        let data = try Data(contentsOf: Self.fixturesDirectory.appendingPathComponent("\(name).json"))
        return try JSONSerialization.jsonObject(with: data) as! NSDictionary
    }

    private func decode(_ response: KeelResponse) throws -> NSDictionary {
        try JSONSerialization.jsonObject(with: Data(response.bodyBytes)) as! NSDictionary
    }

    @Test func okMatchesItsFixture() throws {
        let response = KeelEnvelope.ok(["host_name": "synthetic-host"])
        #expect(try decode(response) == (try loadFixture("ok")))
        #expect(response.statusCode == 200)
    }

    private static let errorFixtures: [(KeelErrorKind, String, String)] = [
        (.unauthenticated, "unauthenticated", "no resolvable identity"),
        (.forbidden, "forbidden", "identity resolved and lacks the capability"),
        (.noSuchMethod, "no_such_method", "the endpoint does not serve this verb"),
        (.noSuchSession, "no_such_session", "no session by that name"),
        (.noSuchPath, "no_such_path", "no file at that path"),
        (.refused, "refused", "the verb ran and declined"),
        (.contained, "contained", "the path resolved outside the admitted roots"),
        (.unavailable, "unavailable", "the endpoint cannot serve this right now"),
    ]

    @Test(arguments: errorFixtures) func errorKindMatchesItsFixture(_ fixture: (KeelErrorKind, String, String)) throws {
        let (kind, fixtureName, message) = fixture
        let response = KeelEnvelope.error(kind, message: message)
        #expect(try decode(response) == (try loadFixture(fixtureName)))
    }

    /// Every fixture's `kind` string round-trips through `KeelErrorKind`'s
    /// own raw value — the taxonomy table and the fixture set naming the
    /// same eight strings, checked independently of the per-field
    /// comparison above.
    @Test(arguments: errorFixtures) func fixtureKindStringMatchesTheEnumRawValue(_ fixture: (KeelErrorKind, String, String)) {
        let (kind, fixtureName, _) = fixture
        #expect(kind.rawValue == fixtureName)
    }

    /// The contract fixes `unauthenticated` at 401 and `forbidden` at 403;
    /// the rest are this daemon's own convention (`KeelErrorKind.
    /// httpStatusCode`'s own doc comment). Pins every kind's status so a
    /// change to either fixed value, or to the convention for the rest,
    /// is caught here rather than only downstream.
    private static let expectedStatusCodes: [(KeelErrorKind, Int)] = [
        (.unauthenticated, 401),
        (.forbidden, 403),
        (.noSuchMethod, 404),
        (.noSuchSession, 404),
        (.noSuchPath, 404),
        (.refused, 409),
        (.contained, 404),
        (.unavailable, 503),
    ]

    @Test(arguments: expectedStatusCodes) func httpStatusCodeMatchesTheContract(_ fixture: (KeelErrorKind, Int)) {
        let (kind, expectedStatus) = fixture
        #expect(kind.httpStatusCode == expectedStatus)
    }
}
