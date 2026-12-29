package com.saasagent.sdk.android

import android.content.Context
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import com.saasagent.sdk.auth.TokenSession
import com.saasagent.sdk.auth.TokenStore
import com.saasagent.sdk.protocol.SaasAgentJson
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.encodeToString
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Hardware-backed Android Keystore (AES-256-GCM) implementation of [TokenStore].
 *
 * Encrypts the serialized [TokenSession] before persisting to private [SharedPreferences],
 * avoiding plaintext JWT / refresh-token storage on disk.
 */
class AndroidKeystoreTokenStore(
    context: Context,
    prefsName: String = "saas_agent_secure_tokens",
    private val keyAlias: String = "saas_agent_token_aes_key",
) : TokenStore {
    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(prefsName, Context.MODE_PRIVATE)
    private val mutex = Mutex()

    @Volatile
    private var cached: TokenSession? = null

    @Volatile
    private var loaded: Boolean = false

    override suspend fun getSession(): TokenSession? = mutex.withLock {
        if (loaded) return@withLock cached
        val raw = withContext(Dispatchers.IO) {
            prefs.getString(KEY_SESSION_BLOB, null)?.let { decryptBlob(it) }
        }
        cached = raw?.let { runCatching { SaasAgentJson.decodeFromString<TokenSession>(it) }.getOrNull() }
        loaded = true
        cached
    }

    override suspend fun saveSession(session: TokenSession) {
        mutex.withLock {
            val json = SaasAgentJson.encodeToString(session)
            withContext(Dispatchers.IO) {
                val encrypted = encryptBlob(json)
                prefs.edit().putString(KEY_SESSION_BLOB, encrypted).apply()
            }
            cached = session
            loaded = true
        }
    }

    override suspend fun clear() {
        mutex.withLock {
            withContext(Dispatchers.IO) {
                prefs.edit().remove(KEY_SESSION_BLOB).apply()
            }
            cached = null
            loaded = true
        }
    }

    private fun getOrCreateKey(): SecretKey {
        val ks = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = ks.getKey(keyAlias, null) as? SecretKey
        if (existing != null) return existing

        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        val spec = KeyGenParameterSpec.Builder(
            keyAlias,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        generator.init(spec)
        return generator.generateKey()
    }

    private fun encryptBlob(plaintext: String): String {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey())
        val iv = cipher.iv
        val ciphertext = cipher.doFinal(plaintext.toByteArray(Charsets.UTF_8))
        val ivB64 = Base64.encodeToString(iv, Base64.NO_WRAP)
        val ctB64 = Base64.encodeToString(ciphertext, Base64.NO_WRAP)
        return "$ivB64:$ctB64"
    }

    private fun decryptBlob(blob: String): String? {
        val parts = blob.split(":", limit = 2)
        if (parts.size != 2) return null
        return runCatching {
            val iv = Base64.decode(parts[0], Base64.NO_WRAP)
            val ciphertext = Base64.decode(parts[1], Base64.NO_WRAP)
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateKey(), GCMParameterSpec(128, iv))
            String(cipher.doFinal(ciphertext), Charsets.UTF_8)
        }.getOrNull()
    }

    companion object {
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
        private const val KEY_SESSION_BLOB = "token_session_v1"
    }
}
