import Foundation
import IndividuatorCore
import IndividuatorDaemonCore
import IndividuatorNetwork
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

// The Individuator's root LaunchDaemon (platform/decisions/0092; CQ·447
// slice 3). Thin entry point only — every decision this process makes
// (the peer check, the Bosun's certificate checks, the one `register`
// operation) lives in IndividuatorCore/IndividuatorNetwork/
// IndividuatorDaemonCore, tested there without ever running this main as
// root or touching a real Secure Enclave key.

// launchd's StandardOutPath sends stdout to a plain file, where C stdio is
// fully buffered rather than line-buffered, so `print(keyStartup.logLine)`
// below would sit in libc's buffer for as long as this daemon keeps serving
// — which is forever — and never reach the file install-individuator polls
// for it in. Line-buffer stdout before any other write reaches it, so every
// line this process prints lands in the log file at once. (Nothing here
// writes to stderr through stdio — `fail` below calls `FileHandle.write`
// directly, which is an unbuffered `write(2)` — so stderr needs no such
// call.)
setvbuf(stdout, nil, _IOLBF, 0)

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

func option(_ args: [String], _ name: String) -> String? {
    guard let idx = args.firstIndex(of: name), idx + 1 < args.count else { return nil }
    return args[idx + 1]
}

let args = Array(CommandLine.arguments.dropFirst())
let configPath = option(args, "--config").map { URL(fileURLWithPath: $0) } ?? IndividuatorPaths.defaultRootConfigPath
let keyDir = option(args, "--key-dir").map { URL(fileURLWithPath: $0) } ?? IndividuatorPaths.defaultKeyDirectory
let socketPath = option(args, "--socket") ?? IndividuatorPaths.defaultDaemonSocketPath.path
let forwardingSocketPath = option(args, "--forwarding-socket") ?? IndividuatorPaths.defaultForwardingSocketPath.path
let keelSocketPath = option(args, "--keel-socket") ?? IndividuatorPaths.defaultKeelSocketPath.path

let config: IndividuatorRootConfig
do {
    config = try IndividuatorRootConfig.load(from: configPath)
} catch {
    fail("individuator-daemon: \(error)")
}

let keyStore = KeyFileStore(directory: keyDir, fileName: IndividuatorPaths.softwareKeyFileName)
let certStore = KeyFileStore(directory: keyDir, fileName: IndividuatorPaths.certificateFileName)

// Creates the software machine key on first start (never regenerating one
// already there) and self-tests it, IN THIS PROCESS, in whatever context
// launchd actually runs this daemon — 2026-10-15: the installer's own
// `sudo individuator self-test` used to pass inside the operator's login
// session, a context this daemon never runs in, and told nobody whether
// the same signing operation would succeed here. A failed self-test logs
// why and exits non-zero rather than ever serving the socket with a key
// nobody has proven can sign.
let keyStartup: DaemonKeyStartupResult
do {
    keyStartup = try DaemonKeyStartup.prepareKey(store: keyStore, effectiveUID: geteuid())
} catch {
    fail("individuator-daemon: \(error)")
}
print(keyStartup.logLine)

// No certificate check here: this daemon must be able to start and serve
// its socket before one exists, because the certificate request (CLI
// `csr`, run by the operator under sudo) needs the key this process just
// created. `CertificateGatedRegistrationTransport` reads the certificate
// fresh on every `register` call and refuses that one request, under its
// own named reason, until a certificate has been adopted.
let transport = CertificateGatedRegistrationTransport(
    config: config, machineKey: keyStartup.key, certificateStore: certStore)
let authorizationTransport = CertificateGatedAuthorizationTransport(
    config: config, machineKey: keyStartup.key, certificateStore: certStore)
// `IndividuatorRootConfig.load` already refuses a repeated uid, but this
// builds the dictionary with a loop that assigns each entry by its uid key
// rather than `Dictionary(uniqueKeysWithValues:)`, so a duplicate slipping
// past that check — a config built directly rather than through `load` —
// keeps the last entry instead of trapping the daemon at startup.
var admittedAccounts: [uid_t: String] = [:]
var admittedEntities: [uid_t: String] = [:]
for entry in config.admittedAccounts {
    admittedAccounts[entry.uid] = entry.account
    if let entity = entry.entity {
        admittedEntities[entry.uid] = entity
    }
}
// The register socket's library-card operations (E15·2 slice S3,
// platform/specs/library-card-client-plan PR 2): a root-held redeemer
// credential, read fresh on every `redeem`/`revoke` call from the same
// key directory as the machine key and certificate, never once at
// startup — see `CertificateGatedCardTransport`'s own doc comment.
let redeemerTokenStore = KeyFileStore(directory: keyDir, fileName: IndividuatorPaths.redeemerTokenFileName)
let cardTransport = CertificateGatedCardTransport(
    config: config, machineKey: keyStartup.key, certificateStore: certStore, redeemerTokenStore: redeemerTokenStore)
// The daemon's own memory of a card `end_run_cards` could not confirm
// revoked (issue_01M7M3FSQ7GA3GQV6RCM864FRC), a sibling of the redeemer
// token in the same root-owned key directory. `pendingRevocationScheduler`
// runs every retry sweep on its own thread, started here and never on the
// register socket's accept loop below — `start()` only detaches that
// thread and returns at once, and `signalSweep()` only wakes it, so a
// backlog left by a prior crash or a Library outage gets its first sweep
// signaled on this process's own start-up without delaying `server.run()`
// (and the bind/listen inside it) by even one of that sweep's own
// timeouts. `RegisterRequestHandler.handleEndRunCards` signals another
// sweep at the end of every later call.
let pendingRevocations = PendingRevocationStore(directory: keyDir)
let pendingRevocationScheduler = PendingRevocationRetryScheduler(store: pendingRevocations, transport: cardTransport)
pendingRevocationScheduler.start()
pendingRevocationScheduler.signalSweep()
// Shared with the forwarding handler below (E15·2 slice S4): a card
// `redeem_card` registers here must be the same table the forwarding
// socket resolves `X-Individuator-Card` against, or a redeemed card could
// never be presented.
let cards = CardTable()
let handler = RegisterRequestHandler(
    admittedAccounts: admittedAccounts, transport: transport, authorizationTransport: authorizationTransport,
    sessions: SessionTable(), admittedEntities: admittedEntities, cardTransport: cardTransport,
    pendingRevocations: pendingRevocations, pendingRevocationScheduler: pendingRevocationScheduler, cards: cards)
let server = RegisterSocketServer(socketPath: socketPath, handler: handler)

// The forwarding socket (E12·2 slice S5b; 0092 "The Individuator carries a
// sessions-only host's clients to the Keel") is served only when the
// root-owned config names a Library destination — see
// `ForwardingServingDecision`'s own doc comment for why that one field is
// the switch. Run on its own thread: `RegisterSocketServer.run()` below
// never returns, and the two sockets' accept loops are independent of
// each other.
if ForwardingServingDecision.shouldServeForwarding(config: config) {
    let forwardingTransport = CertificateGatedForwardingTransport(
        config: config, machineKey: keyStartup.key, certificateStore: certStore)
    let forwardingHandler = ForwardingConnectionHandler(
        admittedUIDs: Set(admittedAccounts.keys), allowlist: ForwardingAllowlist.entries,
        libraryAddress: config.libraryAddress, bosunAddress: config.bosunAddress, upstream: forwardingTransport,
        cards: cards)
    let forwardingServer = ForwardingSocketServer(socketPath: forwardingSocketPath, handler: forwardingHandler)
    Thread.detachNewThread {
        do {
            try forwardingServer.run()
        } catch {
            FileHandle.standardError.write("individuator-daemon: forwarding socket: \(error)\n".data(using: .utf8)!)
        }
    }
    print("individuator-daemon: serving the forwarding socket at \(forwardingSocketPath)")
} else {
    print("individuator-daemon: no library_address configured; the forwarding socket is not served")
}

// The Keel socket (CQ·688; platform/contracts/deck-keel-wire): served
// unconditionally, unlike the forwarding socket above — `host-name` needs
// no Library destination or any other config field to answer. Run on its
// own thread, the same way the forwarding socket's is, so a slow or stuck
// Keel peer cannot hold up `RegisterSocketServer.run()` below (which never
// returns) or the forwarding socket's own accept loop.
let keelServer = KeelSocketServer(socketPath: keelSocketPath, handler: KeelConnectionHandler(methods: KeelMethodTable()))
Thread.detachNewThread {
    do {
        try keelServer.run()
    } catch {
        FileHandle.standardError.write("individuator-daemon: keel socket: \(error)\n".data(using: .utf8)!)
    }
}
print("individuator-daemon: serving the Keel socket at \(keelSocketPath)")

do {
    try server.run()
} catch {
    fail("individuator-daemon: \(error)")
}
