package com.saasagent.sdk.runtime

import kotlin.math.log10
import kotlin.math.sqrt

/**
 * Pure-JVM PCM16 (little-endian) RMS and perceptual UI level meter for real-time voice waveforms.
 */
object PcmAudioMeter {
    private const val MIN_DB = -55.0
    private const val MAX_DB = -6.0
    private const val DB_RANGE = MAX_DB - MIN_DB
    private const val SILENCE_RMS = 1e-4f
    private const val UI_SNAP_FLOOR = 0.005f
    private const val DECAY_SNAP_FLOOR = 0.02f

    /**
     * Computes normalized linear RMS in `[0f, 1f]` for signed 16-bit little-endian PCM bytes.
     */
    fun computeRmsNormalized(
        pcm16LittleEndian: ByteArray,
        length: Int = pcm16LittleEndian.size,
    ): Float {
        val safeLength = length.coerceIn(0, pcm16LittleEndian.size)
        val sampleCount = safeLength / 2
        if (sampleCount <= 0) return 0f

        var sumSquares = 0.0
        for (i in 0 until sampleCount) {
            val offset = i * 2
            val lo = pcm16LittleEndian[offset].toInt() and 0xFF
            val hi = pcm16LittleEndian[offset + 1].toInt()
            val sample = ((hi shl 8) or lo).toShort()
            val normalized = sample / 32768.0
            sumSquares += normalized * normalized
        }
        return sqrt(sumSquares / sampleCount).toFloat().coerceIn(0f, 1f)
    }

    /**
     * Maps linear RMS into a perceptually scaled dBFS level (`[-55 dB, -6 dB] -> [0f, 1f]`)
     * with fast-attack / smooth-release exponential smoothing for UI waveform rendering.
     */
    fun computeUiLevel(
        pcm16LittleEndian: ByteArray,
        length: Int = pcm16LittleEndian.size,
        previousLevel: Float = 0f,
    ): Float {
        val rms = computeRmsNormalized(pcm16LittleEndian, length)
        val target = if (rms <= SILENCE_RMS) {
            0f
        } else {
            val db = 20.0 * log10(rms.toDouble())
            ((db - MIN_DB) / DB_RANGE).toFloat().coerceIn(0f, 1f)
        }
        val prev = previousLevel.coerceIn(0f, 1f)
        val smoothed = if (target >= prev) {
            prev * 0.35f + target * 0.65f
        } else {
            prev * 0.72f + target * 0.28f
        }
        return if (smoothed < UI_SNAP_FLOOR) 0f else smoothed.coerceIn(0f, 1f)
    }

    /**
     * Smoothly decays a previously displayed UI level toward `0f` when playback goes idle.
     */
    fun decayUiLevel(
        previousLevel: Float,
        factor: Float = 0.4f,
    ): Float {
        val decayed = previousLevel.coerceIn(0f, 1f) * factor.coerceIn(0f, 1f)
        return if (decayed < DECAY_SNAP_FLOOR) 0f else decayed
    }
}
