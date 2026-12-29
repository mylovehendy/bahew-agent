package com.saasagent.sdk.android

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.provider.OpenableColumns
import com.saasagent.sdk.SaasAgentClient
import com.saasagent.sdk.error.SaasAgentException
import com.saasagent.sdk.protocol.FileMetadata
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import java.io.ByteArrayOutputStream
import kotlin.math.max

data class AttachmentOptions(
    val purpose: String = "attachment",
    val maxUploadBytes: Long = DEFAULT_MAX_UPLOAD_BYTES,
    val maxImageDimensionPx: Int = 2048,
    val jpegQuality: Int = 85,
    val metadata: JsonObject? = null,
) {
    companion object {
        const val DEFAULT_MAX_UPLOAD_BYTES: Long = 10L * 1024L * 1024L // Matches SAAS_AGENT_MAX_UPLOAD_BYTES
    }
}

/**
 * Android `Uri` multimodal attachment pre-processor & uploader targeting `POST /v1/files`.
 *
 * Downscales large camera photos on-device and validates `maxUploadBytes` before hitting the
 * network, preventing wasted cellular data on guaranteed `400 DomainError` rejections.
 */
class AndroidAttachmentProcessor(
    private val context: Context,
    private val client: SaasAgentClient,
) {
    private val contentResolver = context.applicationContext.contentResolver

    suspend fun uploadUri(
        uri: Uri,
        options: AttachmentOptions = AttachmentOptions(),
    ): FileMetadata {
        val (filename, mimeType, bytes) = preparePayload(uri, options)
        return client.files.upload(
            filename = filename,
            contentType = mimeType,
            bytes = bytes,
            purpose = options.purpose,
            metadata = options.metadata,
        )
    }

    internal suspend fun preparePayload(
        uri: Uri,
        options: AttachmentOptions,
    ): Triple<String, String, ByteArray> = withContext(Dispatchers.IO) {
        val rawMime = contentResolver.getType(uri) ?: "application/octet-stream"
        val rawName = resolveDisplayName(uri) ?: defaultFilenameForMime(rawMime)

        val rawBytes = contentResolver.openInputStream(uri)?.use { it.readBytes() }
            ?: throw SaasAgentException("Unable to open attachment URI: $uri")
        if (rawBytes.isEmpty()) {
            throw SaasAgentException("Selected attachment is empty: $rawName")
        }

        val (finalName, finalMime, finalBytes) = if (
            rawMime.startsWith("image/") &&
            rawMime != "image/gif" &&
            (rawBytes.size > options.maxUploadBytes || options.maxImageDimensionPx > 0)
        ) {
            compressImageIfLarger(rawName, rawMime, rawBytes, options)
        } else {
            Triple(rawName, rawMime, rawBytes)
        }

        if (finalBytes.size > options.maxUploadBytes) {
            throw SaasAgentException(
                "Attachment '$finalName' (${finalBytes.size} bytes) exceeds maxUploadBytes (${options.maxUploadBytes})",
            )
        }
        Triple(finalName, finalMime, finalBytes)
    }

    private fun compressImageIfLarger(
        filename: String,
        mimeType: String,
        rawBytes: ByteArray,
        options: AttachmentOptions,
    ): Triple<String, String, ByteArray> {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(rawBytes, 0, rawBytes.size, bounds)
        if (bounds.outWidth <= 0 || bounds.outHeight <= 0) {
            return Triple(filename, mimeType, rawBytes)
        }

        val maxSide = max(bounds.outWidth, bounds.outHeight)
        val needsResize = options.maxImageDimensionPx in 1 until maxSide
        val needsReencode = rawBytes.size > options.maxUploadBytes || mimeType == "image/heic" || mimeType == "image/heif"
        if (!needsResize && !needsReencode) {
            return Triple(filename, mimeType, rawBytes)
        }

        var sampleSize = 1
        while (options.maxImageDimensionPx > 0 && (maxSide / sampleSize) > options.maxImageDimensionPx) {
            sampleSize *= 2
        }

        val decodeOpts = BitmapFactory.Options().apply { inSampleSize = sampleSize }
        val bitmap = BitmapFactory.decodeByteArray(rawBytes, 0, rawBytes.size, decodeOpts)
            ?: return Triple(filename, mimeType, rawBytes)

        return try {
            val out = ByteArrayOutputStream()
            bitmap.compress(Bitmap.CompressFormat.JPEG, options.jpegQuality, out)
            val jpegBytes = out.toByteArray()
            val normalizedName = filename.substringBeforeLast('.') + ".jpg"
            Triple(normalizedName, "image/jpeg", jpegBytes)
        } finally {
            bitmap.recycle()
        }
    }

    private fun resolveDisplayName(uri: Uri): String? {
        return runCatching {
            contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { cursor ->
                if (cursor.moveToFirst()) cursor.getString(0) else null
            }
        }.getOrNull()
    }

    private fun defaultFilenameForMime(mime: String): String {
        val ext = when {
            mime == "image/jpeg" -> "jpg"
            mime == "image/png" -> "png"
            mime == "application/pdf" -> "pdf"
            mime.startsWith("audio/") -> "m4a"
            mime.startsWith("video/") -> "mp4"
            else -> "bin"
        }
        return "upload.$ext"
    }
}
