import Foundation
import Testing
@testable import IndividuatorDaemonCore

/// `KeelMethodTable` (CQ·688; platform/contracts/deck-keel-wire). `host-name`
/// is the only real entry this item builds; the sixteen session-agent
/// verbs land in a later item and plug into this same table.
struct KeelMethodTableTests {
    private func decode(_ response: KeelResponse) throws -> NSDictionary {
        try JSONSerialization.jsonObject(with: Data(response.bodyBytes)) as! NSDictionary
    }

    @Test func anUnrecognisedVerbAnswersNoSuchMethod() throws {
        let table = KeelMethodTable()
        let decoded = try decode(table.dispatch(verb: "does-not-exist"))
        #expect((decoded["ok"] as? Bool) == false)
        let error = decoded["error"] as? NSDictionary
        #expect((error?["kind"] as? String) == "no_such_method")
    }

    /// `merge` is named by the contract and deliberately unbuilt — it
    /// needs no special case in the table to be refused correctly, since
    /// an un-registered verb already falls through to `no_such_method`.
    @Test func mergeAnswersNoSuchMethod() throws {
        let table = KeelMethodTable()
        let decoded = try decode(table.dispatch(verb: "merge"))
        let error = decoded["error"] as? NSDictionary
        #expect((error?["kind"] as? String) == "no_such_method")
    }

    @Test func hostNameAnswersOkWithANonEmptyShortName() throws {
        let table = KeelMethodTable()
        let decoded = try decode(table.dispatch(verb: "host-name"))
        #expect((decoded["ok"] as? Bool) == true)
        let result = decoded["result"] as? NSDictionary
        #expect((result?["host_name"] as? String)?.isEmpty == false)
    }

    /// The test-only registration seam: proves the table dispatches by
    /// name to whatever handler is registered, independent of `host-name`'s
    /// own real syscall-backed handler.
    @Test func aRegisteredTestVerbIsDispatchedToItsOwnHandler() throws {
        var table = KeelMethodTable()
        table.register("synthetic-ping") { KeelEnvelope.ok(["pong": true]) }
        let decoded = try decode(table.dispatch(verb: "synthetic-ping"))
        let result = decoded["result"] as? NSDictionary
        #expect((result?["pong"] as? Bool) == true)
    }
}
