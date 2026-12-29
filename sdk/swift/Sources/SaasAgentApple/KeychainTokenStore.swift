import Foundation
import SaasAgentCore
#if canImport(Security)
import Security
#endif

/// Stores runtime `TokenSession` securely in the Apple Keychain (iOS/macOS).
/// Falls back to an in-memory actor on non-Security platforms (e.g. Linux CI).
public actor KeychainTokenStore: TokenStore {
    private let service: String
    private let account: String
    private var memoryFallback: TokenSession?

    public init(service: String = "com.saasagent.sdk.auth", account: String = "runtime_token_session") {
        self.service = service
        self.account = account
    }

    public func getSession() -> TokenSession? {
        #if canImport(Security) && (os(iOS) || os(macOS) || os(tvOS) || os(watchOS))
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        guard status == errSecSuccess, let data = result as? Data else {
            return nil
        }
        return try? JSONDecoder().decode(TokenSession.self, from: data)
        #else
        return memoryFallback
        #endif
    }

    public func saveSession(_ session: TokenSession) {
        #if canImport(Security) && (os(iOS) || os(macOS) || os(tvOS) || os(watchOS))
        guard let data = try? JSONEncoder().encode(session) else { return }
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        let attributes: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        let updateStatus = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if updateStatus == errSecItemNotFound {
            var addQuery = query
            addQuery.merge(attributes) { _, new in new }
            SecItemAdd(addQuery as CFDictionary, nil)
        }
        #else
        memoryFallback = session
        #endif
    }

    public func clear() {
        #if canImport(Security) && (os(iOS) || os(macOS) || os(tvOS) || os(watchOS))
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
        #else
        memoryFallback = nil
        #endif
    }
}
