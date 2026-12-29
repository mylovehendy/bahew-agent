package com.saasagent.sdk.auth

import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/**
 * End-user runtime token session.
 *
 * Mobile clients MUST only hold end-user JWT + refresh tokens obtained from the
 * host app backend (`/v1/apps/users/exchange-token`) or OIDC IdP — never `sk-app-*` API keys.
 */
@Serializable
data class TokenSession(
    @SerialName("access_token")
    val accessToken: String,
    @SerialName("refresh_token")
    val refreshToken: String? = null,
    @SerialName("token_type")
    val tokenType: String = "bearer",
    @SerialName("expires_in")
    val expiresInSeconds: Long = 3600,
    @SerialName("expires_at_epoch_seconds")
    val expiresAtEpochSeconds: Long? = null,
    @SerialName("user_id")
    val userId: String? = null,
    @SerialName("app_id")
    val appId: String? = null,
    val scopes: List<String> = emptyList(),
) {
    fun isExpiringSoon(
        nowEpochSeconds: Long = System.currentTimeMillis() / 1000L,
        leewaySeconds: Long = 60L,
    ): Boolean {
        val exp = expiresAtEpochSeconds ?: return false
        return nowEpochSeconds + leewaySeconds >= exp
    }
}

interface TokenStore {
    suspend fun getSession(): TokenSession?
    suspend fun saveSession(session: TokenSession)
    suspend fun clear()
}

class InMemoryTokenStore(initial: TokenSession? = null) : TokenStore {
    private val mutex = Mutex()
    private var current: TokenSession? = initial

    override suspend fun getSession(): TokenSession? = mutex.withLock { current }

    override suspend fun saveSession(session: TokenSession) {
        mutex.withLock { current = session }
    }

    override suspend fun clear() {
        mutex.withLock { current = null }
    }
}

/**
 * Optional headers for external OIDC JWT authentication (`X-App-Id` / `X-App-Slug`).
 */
data class RuntimeAuthOptions(
    val appId: String? = null,
    val appSlug: String? = null,
    val refreshLeewaySeconds: Long = 60L,
)

/**
 * Coordinates runtime JWT access and single-flight refresh rotation.
 *
 * `POST /v1/auth/refresh` performs refresh-token reuse detection on the server and
 * revokes the entire token family if the same refresh token is submitted concurrently.
 * [AuthCoordinator] serializes refreshes behind a [Mutex] and compares the failed
 * token against the latest stored access token so concurrent 401 responses share one refresh.
 */
class AuthCoordinator(
    private val tokenStore: TokenStore,
    private val refresher: suspend (refreshToken: String) -> TokenSession,
    private val options: RuntimeAuthOptions = RuntimeAuthOptions(),
    private val clockEpochSeconds: () -> Long = { System.currentTimeMillis() / 1000L },
) {
    private val refreshMutex = Mutex()

    suspend fun currentAccessToken(): String? {
        val session = tokenStore.getSession() ?: return null
        if (!session.isExpiringSoon(clockEpochSeconds(), options.refreshLeewaySeconds)) {
            return session.accessToken
        }
        val rt = session.refreshToken ?: return session.accessToken
        return refreshWithSingleFlight(expectedCurrentAccessToken = session.accessToken, explicitRefreshToken = rt)
    }

    /**
     * Refreshes the session after a 401 response if another coroutine has not already rotated it.
     * Returns the new access token, or null if no refresh token is available or refresh failed.
     */
    suspend fun refreshAfterUnauthorized(failedAccessToken: String?): String? {
        val session = tokenStore.getSession() ?: return null
        val rt = session.refreshToken ?: return null
        return refreshWithSingleFlight(
            expectedCurrentAccessToken = failedAccessToken,
            explicitRefreshToken = rt,
        )
    }

    private suspend fun refreshWithSingleFlight(
        expectedCurrentAccessToken: String?,
        explicitRefreshToken: String,
    ): String? = refreshMutex.withLock {
        val latest = tokenStore.getSession() ?: return@withLock null
        if (
            expectedCurrentAccessToken != null &&
            latest.accessToken != expectedCurrentAccessToken &&
            !latest.isExpiringSoon(clockEpochSeconds(), options.refreshLeewaySeconds)
        ) {
            return@withLock latest.accessToken
        }
        val refreshToUse = latest.refreshToken ?: explicitRefreshToken
        val rotated = refresher(refreshToUse)
        val normalized = if (rotated.expiresAtEpochSeconds == null && rotated.expiresInSeconds > 0) {
            rotated.copy(expiresAtEpochSeconds = clockEpochSeconds() + rotated.expiresInSeconds)
        } else {
            rotated
        }
        tokenStore.saveSession(normalized)
        normalized.accessToken
    }

    suspend fun setSession(session: TokenSession) {
        val normalized = if (session.expiresAtEpochSeconds == null && session.expiresInSeconds > 0) {
            session.copy(expiresAtEpochSeconds = clockEpochSeconds() + session.expiresInSeconds)
        } else {
            session
        }
        tokenStore.saveSession(normalized)
    }

    suspend fun clearSession() {
        tokenStore.clear()
    }
}
