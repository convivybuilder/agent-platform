import Foundation
import IndividuatorNetwork
import Dispatch

/// Runs `PendingRevocationStore.retryAll` on its own thread, never on the
/// register socket's accept loop (issue_01M7M3FSQ7GA3GQV6RCM864FRC: a
/// Library outage — exactly when the pending file is full — used to stall
/// `register`/`authorize`/`redeem_card`/`end_run_cards` for every local
/// caller, for as long as a full sweep's own transport timeouts took,
/// because the sweep ran inline on that same accept loop). `start()`
/// detaches this type's loop the same way `main.swift` already detaches
/// the forwarding and Keel sockets' own threads, and returns immediately
/// — it never itself performs a sweep on the caller's thread. A caller
/// (daemon start-up, or `RegisterRequestHandler.handleEndRunCards`) calls
/// `signalSweep()` to ask for a sweep soon; neither call blocks on one
/// actually running.
public final class PendingRevocationRetryScheduler {
    private let store: PendingRevocationStore
    private let transport: LibraryCardTransport
    private let sweepInterval: TimeInterval
    private let semaphore = DispatchSemaphore(value: 0)
    private let signalLock = NSLock()
    private var signalPending = false

    /// `sweepInterval` is how long an idle loop waits for a `signalSweep()`
    /// before sweeping anyway — the fallback that keeps retrying a backlog
    /// left over from a call whose own reply already went out before a
    /// Library outage ended.
    public init(store: PendingRevocationStore, transport: LibraryCardTransport, sweepInterval: TimeInterval = 60) {
        self.store = store
        self.transport = transport
        self.sweepInterval = sweepInterval
    }

    /// Detaches the sweep loop onto its own thread and returns at once.
    /// The loop itself runs forever, one sweep at a time (there is exactly
    /// one thread running it): each pass waits for either `signalSweep()`
    /// or `sweepInterval` to elapse, then calls `store.retryAll`, which is
    /// itself bounded to one Library-outage timeout per sweep.
    public func start() {
        Thread.detachNewThread { [self] in
            while true {
                _ = semaphore.wait(timeout: .now() + sweepInterval)
                signalLock.lock()
                signalPending = false
                signalLock.unlock()
                store.retryAll(transport: transport)
            }
        }
    }

    /// Wakes the sweep loop for a pass soon, without waiting for one to
    /// start or finish. Coalesces: a signal that arrives while an earlier
    /// one is still waiting to be picked up does not queue a second wake,
    /// so a burst of `end_run_cards` calls during an outage costs the loop
    /// no more than one extra pass.
    public func signalSweep() {
        signalLock.lock()
        let shouldWake = !signalPending
        signalPending = true
        signalLock.unlock()
        if shouldWake {
            semaphore.signal()
        }
    }
}
