package com.saasagent.sdk.android

import android.content.Context
import com.saasagent.sdk.SaasAgentClient
import com.saasagent.sdk.SaasAgentConfig
import com.saasagent.sdk.auth.RuntimeAuthOptions
import com.saasagent.sdk.runtime.LiveVoiceSessionController
import com.saasagent.sdk.runtime.ResiliencePolicy
import okhttp3.OkHttpClient
import java.io.Closeable

class SaasAgentAndroidClient internal constructor(
    private val appContext: Context,
    val client: SaasAgentClient,
    val attachments: AndroidAttachmentProcessor,
    val tokenStore: AndroidKeystoreTokenStore,
    val checkpointStore: AndroidSQLiteRunCheckpointStore,
    val networkMonitor: AndroidNetworkMonitor,
) : Closeable {
    /**
     * Create a ready-to-use [LiveVoiceSessionController] backed by [AndroidLiveAudioEngine]
     * and binary raw PCM WebSocket transport.
     */
    fun openLiveVoiceSession(
        conversationId: String,
        audioConfig: LiveAudioConfig = LiveAudioConfig(),
        preferBinaryAudio: Boolean = true,
    ): LiveVoiceSessionController {
        val ws = client.openWebSocket(conversationId)
        val audio = AndroidLiveAudioEngine(
            wsClient = ws,
            config = audioConfig,
            context = appContext,
        )
        return LiveVoiceSessionController(
            wsClient = ws,
            audioEngine = audio,
            preferBinaryAudio = preferBinaryAudio,
        )
    }

    override fun close() {
        networkMonitor.close()
        checkpointStore.close()
    }
}

/**
 * Convenience factory wiring Android Keystore tokens, SQLite Run checkpoints,
 * ConnectivityManager network monitoring, and attachment pre-processing.
 */
object SaasAgentAndroid {
    fun create(
        context: Context,
        baseUrl: String,
        authOptions: RuntimeAuthOptions = RuntimeAuthOptions(),
        resiliencePolicy: ResiliencePolicy = ResiliencePolicy(),
        okHttpClient: OkHttpClient? = null,
    ): SaasAgentAndroidClient {
        val appCtx = context.applicationContext
        val tokenStore = AndroidKeystoreTokenStore(appCtx)
        val checkpointStore = AndroidSQLiteRunCheckpointStore(appCtx)
        val networkMonitor = AndroidNetworkMonitor(appCtx)

        val cfg = SaasAgentConfig(
            baseUrl = baseUrl,
            tokenStore = tokenStore,
            checkpointStore = checkpointStore,
            networkMonitor = networkMonitor,
            authOptions = authOptions,
            resiliencePolicy = resiliencePolicy,
            okHttpClient = okHttpClient ?: com.saasagent.sdk.transport.SaasAgentHttpClient.defaultOkHttpClient(),
        )
        val coreClient = SaasAgentClient(cfg)
        val attachments = AndroidAttachmentProcessor(appCtx, coreClient)
        return SaasAgentAndroidClient(
            appContext = appCtx,
            client = coreClient,
            attachments = attachments,
            tokenStore = tokenStore,
            checkpointStore = checkpointStore,
            networkMonitor = networkMonitor,
        )
    }
}
