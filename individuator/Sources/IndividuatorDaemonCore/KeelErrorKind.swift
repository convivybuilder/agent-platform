import Foundation

/// The Deck-to-Keel wire's error taxonomy (platform/contracts/deck-keel-wire).
/// Every case here is SERVER-originated and this type exists to be emitted
/// by this daemon; `transport` is the contract's one client-side kind — no
/// JSON body ever arrives for it, so a server has nothing to encode and
/// this enum carries no case for it.
public enum KeelErrorKind: String, Equatable {
    case unauthenticated
    case forbidden
    case noSuchMethod = "no_such_method"
    case noSuchSession = "no_such_session"
    case noSuchPath = "no_such_path"
    case refused
    case contained
    case unavailable

    /// The HTTP status this daemon answers with for each kind. The contract
    /// states only two of these (`unauthenticated` is 401, `forbidden` is
    /// 403); the rest follow ordinary HTTP convention, chosen here rather
    /// than specified there, because the contract makes `kind` — never the
    /// status line — the only field a client may switch on.
    public var httpStatusCode: Int {
        switch self {
        case .unauthenticated: return 401
        case .forbidden: return 403
        case .noSuchMethod, .noSuchSession, .noSuchPath, .contained: return 404
        case .refused: return 409
        case .unavailable: return 503
        }
    }
}
