import Foundation

public extension NSLock {
    /// iOS 15 / macOS 12 / Linux compatible equivalent of `NSLock.withLock`.
    @discardableResult
    func sync<T>(_ body: () throws -> T) rethrows -> T {
        lock()
        defer { unlock() }
        return try body()
    }
}
