package com.saasagent.sdk.transport

import com.saasagent.sdk.auth.AuthCoordinator
import com.saasagent.sdk.auth.RuntimeAuthOptions
import com.saasagent.sdk.error.SaasAgentApiException
import com.saasagent.sdk.error.SaasAgentNetworkException
import com.saasagent.sdk.error.SaasAgentProtocolException
import com.saasagent.sdk.protocol.AguiEventParser
import com.saasagent.sdk.protocol.AguiSseFrame
import com.saasagent.sdk.protocol.SaasAgentJson
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.flowOn
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import okhttp3.Call
import okhttp3.Callback
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okio.BufferedSource
import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

class SaasAgentHttpClient(
    baseUrl: String,
    val okHttpClient: OkHttpClient = defaultOkHttpClient(),
    val authCoordinator: AuthCoordinator,
    val authOptions: RuntimeAuthOptions = RuntimeAuthOptions(),
) {
    val baseUrl: String = baseUrl.trimEnd('/')

    companion object {
        private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()
        private val OCTET_MEDIA_TYPE = "application/octet-stream".toMediaType()

        fun defaultOkHttpClient(): OkHttpClient {
            return OkHttpClient.Builder()
                .connectTimeout(15, TimeUnit.SECONDS)
                .readTimeout(0, TimeUnit.SECONDS) // Allow long-lived SSE & WS streams
                .writeTimeout(30, TimeUnit.SECONDS)
                .pingInterval(20, TimeUnit.SECONDS)
                .build()
        }
    }

    suspend inline fun <reified T> getJson(
        path: String,
        query: Map<String, String?> = emptyMap(),
        headers: Map<String, String> = emptyMap(),
    ): T {
        val raw = requestRaw("GET", path, query = query, headers = headers)
        return decodeJson(raw)
    }

    suspend inline fun <reified Req, reified Res> postJson(
        path: String,
        body: Req,
        query: Map<String, String?> = emptyMap(),
        headers: Map<String, String> = emptyMap(),
    ): Res {
        val encoded = SaasAgentJson.encodeToString(body).toRequestBody("application/json; charset=utf-8".toMediaType())
        val raw = requestRaw("POST", path, query = query, headers = headers, body = encoded)
        return decodeJson(raw)
    }

    suspend inline fun <reified Req, reified Res> patchJson(
        path: String,
        body: Req,
        headers: Map<String, String> = emptyMap(),
    ): Res {
        val encoded = SaasAgentJson.encodeToString(body).toRequestBody("application/json; charset=utf-8".toMediaType())
        val raw = requestRaw("PATCH", path, headers = headers, body = encoded)
        return decodeJson(raw)
    }

    suspend inline fun <reified Req, reified Res> putJson(
        path: String,
        body: Req,
        headers: Map<String, String> = emptyMap(),
    ): Res {
        val encoded = SaasAgentJson.encodeToString(body).toRequestBody("application/json; charset=utf-8".toMediaType())
        val raw = requestRaw("PUT", path, headers = headers, body = encoded)
        return decodeJson(raw)
    }

    suspend fun delete(
        path: String,
        headers: Map<String, String> = emptyMap(),
    ) {
        requestRaw("DELETE", path, headers = headers)
    }

    suspend inline fun <reified Res> postMultipartFile(
        path: String,
        filename: String,
        contentType: String,
        bytes: ByteArray,
        purpose: String = "attachment",
        metadataJson: String? = null,
    ): Res {
        val mediaType = runCatching { contentType.toMediaType() }.getOrElse {
            "application/octet-stream".toMediaType()
        }
        val builder = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart("file", filename, bytes.toRequestBody(mediaType))
            .addFormDataPart("purpose", purpose)
        if (!metadataJson.isNullOrBlank()) {
            builder.addFormDataPart("metadata_json", metadataJson)
        }
        val raw = requestRaw("POST", path, body = builder.build())
        return decodeJson(raw)
    }

    suspend fun downloadBytes(path: String): ByteArray {
        val response = executeWithAuthRetry("GET", path, query = emptyMap(), headers = emptyMap(), body = null)
        return response.use { resp ->
            withContext(Dispatchers.IO) {
                resp.body?.bytes() ?: ByteArray(0)
            }
        }
    }

    /**
     * Unauthenticated JSON POST (used internally by `/v1/auth/refresh`).
     */
    suspend inline fun <reified Req, reified Res> postUnauthenticatedJson(
        path: String,
        body: Req,
    ): Res {
        val url = buildUrl(path, emptyMap())
        val encoded = SaasAgentJson.encodeToString(body).toRequestBody("application/json; charset=utf-8".toMediaType())
        val request = Request.Builder()
            .url(url)
            .method("POST", encoded)
            .apply {
                authOptions.appId?.let { header("X-App-Id", it) }
                authOptions.appSlug?.let { header("X-App-Slug", it) }
            }
            .build()
        val resp = awaitCall(request)
        val rawText = resp.use { r ->
            val bodyText = withContext(Dispatchers.IO) { r.body?.string().orEmpty() }
            if (!r.isSuccessful) {
                throw parseApiError(r.code, bodyText)
            }
            bodyText
        }
        return decodeJson(rawText)
    }

    fun streamSse(
        method: String = "GET",
        path: String,
        query: Map<String, String?> = emptyMap(),
        headers: Map<String, String> = emptyMap(),
        jsonBody: String? = null,
    ): Flow<AguiSseFrame> = flow {
        val body = jsonBody?.toRequestBody(JSON_MEDIA_TYPE)
        val mergedHeaders = headers.toMutableMap().apply {
            putIfAbsent("Accept", "text/event-stream")
        }
        val response = executeWithAuthRetry(
            method = method,
            path = path,
            query = query,
            headers = mergedHeaders,
            body = body,
        )
        response.use { resp ->
            val source = resp.body?.source()
                ?: throw SaasAgentProtocolException("SSE response missing body for $path")
            parseSseSource(source) { frame ->
                emit(frame)
            }
        }
    }.flowOn(Dispatchers.IO)

    suspend fun requestRaw(
        method: String,
        path: String,
        query: Map<String, String?> = emptyMap(),
        headers: Map<String, String> = emptyMap(),
        body: RequestBody? = null,
    ): String {
        val response = executeWithAuthRetry(method, path, query, headers, body)
        return response.use { resp ->
            withContext(Dispatchers.IO) {
                resp.body?.string().orEmpty()
            }
        }
    }

    private suspend fun executeWithAuthRetry(
        method: String,
        path: String,
        query: Map<String, String?>,
        headers: Map<String, String>,
        body: RequestBody?,
    ): Response {
        val tokenBefore = authCoordinator.currentAccessToken()
        val firstResp = awaitCall(buildRequest(method, path, query, headers, body, tokenBefore))
        if (firstResp.code != 401) {
            if (!firstResp.isSuccessful) {
                val errBody = firstResp.use { withContext(Dispatchers.IO) { it.body?.string().orEmpty() } }
                throw parseApiError(firstResp.code, errBody)
            }
            return firstResp
        }

        val firstBody = firstResp.use { withContext(Dispatchers.IO) { it.body?.string().orEmpty() } }
        val refreshedToken = runCatching {
            authCoordinator.refreshAfterUnauthorized(tokenBefore)
        }.getOrNull()

        if (refreshedToken.isNullOrBlank()) {
            throw parseApiError(401, firstBody)
        }

        val retryResp = awaitCall(buildRequest(method, path, query, headers, body, refreshedToken))
        if (!retryResp.isSuccessful) {
            val retryBody = retryResp.use { withContext(Dispatchers.IO) { it.body?.string().orEmpty() } }
            throw parseApiError(retryResp.code, retryBody)
        }
        return retryResp
    }

    private fun buildRequest(
        method: String,
        path: String,
        query: Map<String, String?>,
        headers: Map<String, String>,
        body: RequestBody?,
        accessToken: String?,
    ): Request {
        val builder = Request.Builder().url(buildUrl(path, query))
        if (!accessToken.isNullOrBlank()) {
            builder.header("Authorization", "Bearer $accessToken")
        }
        authOptions.appId?.let { builder.header("X-App-Id", it) }
        authOptions.appSlug?.let { builder.header("X-App-Slug", it) }
        for ((k, v) in headers) {
            builder.header(k, v)
        }
        val effectiveBody = if (method == "POST" && body == null) {
            ByteArray(0).toRequestBody(OCTET_MEDIA_TYPE)
        } else {
            body
        }
        builder.method(method, effectiveBody)
        return builder.build()
    }

    fun buildUrl(path: String, query: Map<String, String?>): okhttp3.HttpUrl {
        val normalizedPath = if (path.startsWith("/")) path else "/$path"
        val builder = "$baseUrl$normalizedPath".toHttpUrl().newBuilder()
        for ((k, v) in query) {
            if (v != null) {
                builder.addQueryParameter(k, v)
            }
        }
        return builder.build()
    }

    suspend fun awaitCall(request: Request): Response = suspendCancellableCoroutine { cont ->
        val call = okHttpClient.newCall(request)
        cont.invokeOnCancellation { call.cancel() }
        call.enqueue(
            object : Callback {
                override fun onFailure(call: Call, e: IOException) {
                    if (cont.isCancelled) return
                    cont.resumeWithException(SaasAgentNetworkException("Network failure: ${e.message}", e))
                }

                override fun onResponse(call: Call, response: Response) {
                    if (cont.isCancelled) {
                        response.close()
                        return
                    }
                    cont.resume(response)
                }
            },
        )
    }

    inline fun <reified T> decodeJson(raw: String): T {
        return try {
            SaasAgentJson.decodeFromString<T>(raw)
        } catch (e: Exception) {
            throw SaasAgentProtocolException("Failed to decode JSON response: ${e.message}", e)
        }
    }

    fun parseApiError(statusCode: Int, rawBody: String): SaasAgentApiException {
        var code = "HTTP_ERROR"
        var message = rawBody.ifBlank { "HTTP $statusCode" }
        runCatching {
            val root = SaasAgentJson.parseToJsonElement(rawBody).jsonObject
            val errObj = root["error"] as? JsonObject
            if (errObj != null) {
                code = (errObj["code"] as? JsonPrimitive)?.contentOrNull ?: code
                message = (errObj["message"] as? JsonPrimitive)?.contentOrNull ?: message
            } else {
                val detail = (root["detail"] as? JsonPrimitive)?.contentOrNull
                if (!detail.isNullOrBlank()) {
                    message = detail
                }
            }
        }
        return SaasAgentApiException(statusCode = statusCode, code = code, message = message)
    }

    private suspend fun parseSseSource(
        source: BufferedSource,
        onFrame: suspend (AguiSseFrame) -> Unit,
    ) {
        var currentId: Long? = null
        val dataLines = mutableListOf<String>()

        suspend fun flush() {
            if (dataLines.isEmpty()) {
                currentId = null
                return
            }
            val payload = dataLines.joinToString("\n")
            val seq = currentId
            currentId = null
            dataLines.clear()
            val event = try {
                AguiEventParser.parse(payload)
            } catch (e: Exception) {
                throw SaasAgentProtocolException("Invalid AG-UI SSE JSON frame: ${e.message}", e)
            }
            onFrame(AguiSseFrame(seq = seq, event = event, rawJson = payload))
        }

        try {
            while (!source.exhausted()) {
                currentCoroutineContext().ensureActive()
                val rawLine = source.readUtf8Line() ?: break
                val line = rawLine.removeSuffix("\r")
                when {
                    line.isEmpty() -> flush()
                    line.startsWith(":") -> Unit
                    line.startsWith("id:") -> {
                        currentId = line.removePrefix("id:").trim().toLongOrNull()
                    }
                    line.startsWith("data:") -> {
                        dataLines.add(line.removePrefix("data:").trimStart())
                    }
                }
            }
            flush()
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            throw SaasAgentNetworkException("SSE stream interrupted: ${e.message}", e)
        }
    }
}
