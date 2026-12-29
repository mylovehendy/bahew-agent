import Foundation

/// Persistent storage interface for runtime JWT token sessions.
public protocol TokenStore: Sendable {
    func getSession() async -> TokenSession?
    func saveSession(_ session: TokenSession) async
    func clear() async
}

public actor InMemoryTokenStore: TokenStore {
    private var current: TokenSession?

    public init(initial: TokenSession? = nil) {
        self.current = initial
    }

    public func getSession() -> TokenSession? {
        current
    }

    public func saveSession(_ session: TokenSession) {
        current = session
    }

    public func clear() {
        current = nil
    }
}

/// Optional headers and refresh leeway for OIDC JWT or delegated App API Key calls.
public struct RuntimeAuthOptions: Sendable, Equatable {
    public let appId: String?
    public let appSlug: String?
    public let refreshLeewaySeconds: Int64

    public init(
        appId: String? = nil,
        appSlug: String? = nil,
        refreshLeewaySeconds: Int64 = 60
    ) {
        self.appId = appId
        self.appSlug = appSlug
        self.refreshLeewaySeconds = refreshLeewaySeconds
    }
}

/// Actor enforcing single-flight refresh rotation so concurrent 401 responses share one refresh.
public actor AuthCoordinator {
    private let tokenStore: TokenStore
    private let refresher: @Sendable (String) async throws -> TokenSession
    private let options: RuntimeAuthOptions
    private let clock: @Sendable () -> Int64
    private var inFlightRefresh: Task<String?, Error>?

    public init(
        tokenStore: TokenStore,
        refresher: @escaping @Sendable (String) async throws -> TokenSession,
        options: RuntimeAuthOptions = RuntimeAuthOptions(),
        clock: @escaping @Sendable () -> Int64 = { Int64(Date().timeIntervalSince1970) }
    ) {
        self.tokenStore = tokenStore
        self.refresher = refresher
        self.options = options
        self.clock = clock
    }

    private func normalize(_ session: TokenSession) -> TokenSession {
        if session.expiresAtEpochSeconds == nil, let expiresIn = session.expiresIn, expiresIn > 0 {
            return TokenSession(
                accessToken: session.accessToken,
                refreshToken: session.refreshToken,
                tokenType: session.tokenType,
                expiresIn: session.expiresIn,
                expiresAtEpochSeconds: clock() + Int64(expiresIn),
                userId: session.userId,
                appId: session.appId,
                scopes: session.scopes
            )
        }
        return session
    }

    public func currentAccessToken() async throws -> String? {
        guard let session = await tokenStore.getSession() else { return nil }
        if !session.isExpiringSoon(nowEpochSeconds: clock(), leewaySeconds: options.refreshLeewaySeconds) {
            return session.accessToken
        }
        guard let rt = session.refreshToken, !rt.isEmpty else {
            return session.accessToken
        }
        return try await refreshSingleFlight(expectedAccessToken: session.accessToken, explicitRefreshToken: rt)
    }

    public func refreshAfterUnauthorized(failedAccessToken: String?) async throws -> String? {
        guard let session = await tokenStore.getSession(),
              let rt = session.refreshToken,
              !rt.isEmpty else {
            return nil
        }
        return try await refreshSingleFlight(expectedAccessToken: failedAccessToken, explicitRefreshToken: rt)
    }

    private func refreshSingleFlight(
        expectedAccessToken: String?,
        explicitRefreshToken: String
    ) async throws -> String? {
        if let existingTask = inFlightRefresh {
            let result = try await existingTask.value
            if let result { return result }
            if let latest = await tokenStore.getSession(),
               let expected = expectedAccessToken,
               latest.accessToken != expected,
               !latest.isExpiringSoon(nowEpochSeconds: clock(), leewaySeconds: options.refreshLeewaySeconds) {
                return latest.accessToken
            }
            return nil
        }

        let store = self.tokenStore
        let refresher = self.refresher
        let clock = self.clock
        let leeway = self.options.refreshLeewaySeconds

        let task = Task<String?, Error> {
            guard let latest = await store.getSession() else { return nil }
            if let expected = expectedAccessToken,
               latest.accessToken != expected,
               !latest.isExpiringSoon(nowEpochSeconds: clock(), leewaySeconds: leeway) {
                return latest.accessToken
            }
            let rtToUse = (latest.refreshToken?.isEmpty == false ? latest.refreshToken! : explicitRefreshToken)
            let rotated = try await refresher(rtToUse)
            let normalized: TokenSession
            if rotated.expiresAtEpochSeconds == nil, let expiresIn = rotated.expiresIn, expiresIn > 0 {
                normalized = TokenSession(
                    accessToken: rotated.accessToken,
                    refreshToken: rotated.refreshToken,
                    tokenType: rotated.tokenType,
                    expiresIn: rotated.expiresIn,
                    expiresAtEpochSeconds: clock() + Int64(expiresIn),
                    userId: rotated.userId,
                    appId: rotated.appId,
                    scopes: rotated.scopes
                )
            } else {
                normalized = rotated
            }
            await store.saveSession(normalized)
            return normalized.accessToken
        }

        inFlightRefresh = task
        defer { inFlightRefresh = nil }
        return try await task.value
    }

    public func setSession(_ session: TokenSession) async {
        await tokenStore.saveSession(normalize(session))
    }

    public func getSession() async -> TokenSession? {
        await tokenStore.getSession()
    }

    public func clearSession() async {
        await tokenStore.clear()
    }
}
