import Foundation
import SaasAgentCore
#if canImport(Network)
import Network
#endif

/// `NWPathMonitor`-backed reachability monitor on Apple platforms; always-online on Linux.
public final class AppleNetworkMonitor: NetworkMonitor, @unchecked Sendable {
    private let lock = NSLock()
    private var _isOnline: Bool = true
    private var waiters: [CheckedContinuation<Void, Never>] = []

    #if canImport(Network)
    private let monitor = NWPathMonitor()
    private let queue = DispatchQueue(label: "com.saasagent.sdk.network-monitor")
    #endif

    public init() {
        #if canImport(Network)
        monitor.pathUpdateHandler = { [weak self] path in
            guard let self else { return }
            let online = path.status == .satisfied
            self.setOnline(online)
        }
        monitor.start(queue: queue)
        #endif
    }

    public var isOnline: Bool {
        lock.sync { _isOnline }
    }

    private func setOnline(_ online: Bool) {
        let toResume: [CheckedContinuation<Void, Never>] = lock.sync {
            _isOnline = online
            guard online else { return [] }
            let copy = waiters
            waiters.removeAll()
            return copy
        }
        for c in toResume { c.resume() }
    }

    public func waitUntilOnline() async {
        await withCheckedContinuation { continuation in
            let resumeNow = lock.sync { () -> Bool in
                if _isOnline { return true }
                waiters.append(continuation)
                return false
            }
            if resumeNow {
                continuation.resume()
            }
        }
    }

    public func close() {
        #if canImport(Network)
        monitor.cancel()
        #endif
        setOnline(true)
    }

    deinit {
        close()
    }
}
