package com.saasagent.sdk.android

import android.Manifest
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.Process
import androidx.annotation.RequiresApi
import androidx.annotation.RequiresPermission
import com.saasagent.sdk.runtime.LiveAudioEngine
import com.saasagent.sdk.runtime.LiveAudioRoute
import com.saasagent.sdk.runtime.PcmAudioMeter
import com.saasagent.sdk.transport.ConversationWebSocketClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.channels.ClosedReceiveChannelException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import java.io.Closeable
import java.util.concurrent.atomic.AtomicLong

data class LiveAudioConfig(
    val captureSampleRateHz: Int = 16_000,
    val playbackSampleRateHz: Int = 24_000,
    val chunkDurationMs: Int = 40,
    val defaultAudioRoute: LiveAudioRoute = LiveAudioRoute.AUTO,
    val enableAec: Boolean = true,
    val enableNoiseSuppressor: Boolean = true,
    val enableAutomaticGainControl: Boolean = true,
    val playbackQueueCapacity: Int = 256,
)

/**
 * Full-duplex PCM audio capture & async playback engine for `ws.py` `live_start` / `live_input` / `live_stop`.
 *
 * Implements [LiveAudioEngine]:
 * - Uses `VOICE_COMMUNICATION` + hardware [AcousticEchoCanceler], [NoiseSuppressor], and [AutomaticGainControl]
 * - Supports instant soft mute (keeps [AudioRecord] / AEC / AudioFocus warm without releasing hardware)
 * - Controls output routing (`AUTO`, `SPEAKER`, `EARPIECE`, `BLUETOOTH`, `WIRED_HEADSET`) across API 26–36
 * - Exposes smoothed [inputAudioLevel] and [outputAudioLevel] RMS flows (decoupled from caption UI state)
 * - Runs non-blocking async [AudioTrack] playback with bounded drop-oldest queue and barge-in generation guard
 * - Handles [AudioFocusRequest] loss / transient / duck transitions when [context] is supplied
 */
class AndroidLiveAudioEngine(
    private val wsClient: ConversationWebSocketClient,
    private val config: LiveAudioConfig = LiveAudioConfig(),
    context: Context? = null,
) : LiveAudioEngine, Closeable {
    private data class PlaybackChunk(
        val pcmBytes: ByteArray,
        val sampleRateHz: Int,
        val generation: Long,
    )

    private val appContext: Context? = context?.applicationContext
    private val mainHandler = Handler(Looper.getMainLooper())
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val trackLock = Any()
    private val playbackGeneration = AtomicLong(0L)

    private val _isMuted = MutableStateFlow(false)
    override val isMuted: StateFlow<Boolean> = _isMuted.asStateFlow()

    private val _activeAudioRoute = MutableStateFlow(
        if (config.defaultAudioRoute == LiveAudioRoute.AUTO) LiveAudioRoute.SPEAKER else config.defaultAudioRoute,
    )
    override val activeAudioRoute: StateFlow<LiveAudioRoute> = _activeAudioRoute.asStateFlow()

    private val _availableAudioRoutes = MutableStateFlow(
        setOf(LiveAudioRoute.SPEAKER, LiveAudioRoute.EARPIECE),
    )
    override val availableAudioRoutes: StateFlow<Set<LiveAudioRoute>> = _availableAudioRoutes.asStateFlow()

    private val _inputAudioLevel = MutableStateFlow(0f)
    override val inputAudioLevel: StateFlow<Float> = _inputAudioLevel.asStateFlow()

    private val _outputAudioLevel = MutableStateFlow(0f)
    override val outputAudioLevel: StateFlow<Float> = _outputAudioLevel.asStateFlow()

    @Volatile
    private var muted: Boolean = false

    @Volatile
    private var mutedByAudioFocusLoss: Boolean = false

    @Volatile
    private var preferredRoute: LiveAudioRoute = config.defaultAudioRoute

    @Volatile
    private var currentLiveId: String? = null

    private var captureJob: Job? = null
    private var playbackJob: Job? = null
    private var playbackQueue: Channel<PlaybackChunk> = Channel(
        capacity = config.playbackQueueCapacity.coerceAtLeast(16),
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )

    private var audioRecord: AudioRecord? = null
    private var audioTrack: AudioTrack? = null
    private var currentTrackRateHz: Int = config.playbackSampleRateHz
    private var aec: AcousticEchoCanceler? = null
    private var ns: NoiseSuppressor? = null
    private var agc: AutomaticGainControl? = null

    private var focusRequest: AudioFocusRequest? = null
    private var previousAudioMode: Int? = null
    private var previousSpeakerphoneOn: Boolean? = null
    private var bluetoothScoStarted: Boolean = false
    private var deviceCallback: AudioDeviceCallback? = null
    private var commDeviceListener: Any? = null

    private val audioFocusChangeListener = AudioManager.OnAudioFocusChangeListener { focusChange ->
        when (focusChange) {
            AudioManager.AUDIOFOCUS_LOSS,
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT,
            -> {
                flushPlayback()
                if (!muted) {
                    mutedByAudioFocusLoss = true
                    muted = true
                    _isMuted.value = true
                    _inputAudioLevel.value = 0f
                }
            }

            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> {
                synchronized(trackLock) {
                    runCatching { audioTrack?.setVolume(0.2f) }
                }
            }

            AudioManager.AUDIOFOCUS_GAIN -> {
                synchronized(trackLock) {
                    runCatching { audioTrack?.setVolume(1.0f) }
                }
                if (mutedByAudioFocusLoss) {
                    mutedByAudioFocusLoss = false
                    muted = false
                    _isMuted.value = false
                }
            }
        }
    }

    @RequiresPermission(Manifest.permission.RECORD_AUDIO)
    override fun startCapture(liveId: String, useBinaryTransport: Boolean) {
        stopCapture()
        currentLiveId = liveId
        requestAudioFocus()
        ensurePlaybackWorker()

        val minBuf = AudioRecord.getMinBufferSize(
            config.captureSampleRateHz,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        val chunkBytes = (config.captureSampleRateHz * 2 * config.chunkDurationMs) / 1000
        val bufferSize = maxOf(minBuf, chunkBytes * 2)

        val recorder = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                config.captureSampleRateHz,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                bufferSize,
            )
        } catch (t: Throwable) {
            currentLiveId = null
            abandonAudioFocus()
            throw t
        }

        if (recorder.state != AudioRecord.STATE_INITIALIZED) {
            runCatching { recorder.release() }
            currentLiveId = null
            abandonAudioFocus()
            throw IllegalStateException("AudioRecord failed to initialize (state=${recorder.state})")
        }
        audioRecord = recorder

        if (config.enableAec && runCatching { AcousticEchoCanceler.isAvailable() }.getOrDefault(false)) {
            aec = runCatching {
                AcousticEchoCanceler.create(recorder.audioSessionId)?.apply { enabled = true }
            }.getOrNull()
        }
        if (config.enableNoiseSuppressor && runCatching { NoiseSuppressor.isAvailable() }.getOrDefault(false)) {
            ns = runCatching {
                NoiseSuppressor.create(recorder.audioSessionId)?.apply { enabled = true }
            }.getOrNull()
        }
        if (config.enableAutomaticGainControl && runCatching { AutomaticGainControl.isAvailable() }.getOrDefault(false)) {
            agc = runCatching {
                AutomaticGainControl.create(recorder.audioSessionId)?.apply { enabled = true }
            }.getOrNull()
        }

        runCatching { ensurePlaybackTrack(config.playbackSampleRateHz) }
        val startResult = runCatching { recorder.startRecording() }
        if (startResult.isFailure) {
            releaseRecorderAndEffects()
            currentLiveId = null
            abandonAudioFocus()
            throw startResult.exceptionOrNull()!!
        }

        captureJob = scope.launch {
            val prevPriority = runCatching { Process.getThreadPriority(Process.myTid()) }.getOrNull()
            runCatching { Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO) }
            try {
                val buf = ByteArray(chunkBytes)
                val mime = "audio/pcm;rate=${config.captureSampleRateHz}"
                while (isActive && recorder.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                    val read = recorder.read(buf, 0, buf.size)
                    if (read < 0) {
                        break
                    }
                    if (read == 0) {
                        continue
                    }
                    if (muted) {
                        if (_inputAudioLevel.value != 0f) {
                            _inputAudioLevel.value = 0f
                        }
                        continue
                    }
                    _inputAudioLevel.value = PcmAudioMeter.computeUiLevel(buf, read, _inputAudioLevel.value)
                    val slice = if (read == buf.size) buf.copyOf() else buf.copyOf(read)
                    if (useBinaryTransport) {
                        wsClient.liveInputBinaryPcm(
                            liveId = liveId,
                            pcmBytes = slice,
                            sampleRateHz = config.captureSampleRateHz,
                        )
                    } else {
                        wsClient.liveInputRealtimeBytes(
                            liveId = liveId,
                            bytes = slice,
                            mimeType = mime,
                        )
                    }
                }
            } finally {
                _inputAudioLevel.value = 0f
                if (prevPriority != null) {
                    runCatching { Process.setThreadPriority(prevPriority) }
                }
            }
        }
    }

    override fun setMuted(muted: Boolean) {
        mutedByAudioFocusLoss = false
        this.muted = muted
        _isMuted.value = muted
        if (muted) {
            _inputAudioLevel.value = 0f
        }
    }

    override fun setAudioRoute(route: LiveAudioRoute) {
        preferredRoute = route
        val audioManager = audioManagerOrNull()
        if (audioManager == null || currentLiveId == null) {
            val available = audioManager?.let { queryAvailableRoutes(it) } ?: _availableAudioRoutes.value
            _availableAudioRoutes.value = available
            _activeAudioRoute.value = resolveTargetRoute(route, available)
            return
        }
        applyPreferredAudioRoute(audioManager)
    }

    override fun enqueuePlayback(pcm16Bytes: ByteArray, sampleRateHz: Int) {
        if (pcm16Bytes.isEmpty()) return
        ensurePlaybackWorker()
        playbackQueue.trySend(
            PlaybackChunk(
                pcmBytes = pcm16Bytes,
                sampleRateHz = sampleRateHz,
                generation = playbackGeneration.get(),
            ),
        )
    }

    fun playPcmChunk(pcm16Bytes: ByteArray) {
        enqueuePlayback(pcm16Bytes, config.playbackSampleRateHz)
    }

    override fun flushPlayback() {
        playbackGeneration.incrementAndGet()
        while (playbackQueue.tryReceive().isSuccess) {
            // drain queued unplayed chunks immediately on barge-in
        }
        _outputAudioLevel.value = 0f
        synchronized(trackLock) {
            audioTrack?.run {
                runCatching { pause() }
                runCatching { flush() }
            }
        }
    }

    /**
     * Flushes queued agent audio and signals `activity_start` for natural user interruption.
     */
    override fun bargeIn() {
        flushPlayback()
        currentLiveId?.let { wsClient.liveSignal(liveId = it, activityStart = true) }
    }

    override fun stopCapture() {
        captureJob?.cancel()
        captureJob = null
        currentLiveId?.let { wsClient.liveSignal(liveId = it, audioStreamEnd = true) }
        currentLiveId = null
        _inputAudioLevel.value = 0f
        releaseRecorderAndEffects()
        abandonAudioFocus()
    }

    private fun releaseRecorderAndEffects() {
        runCatching { aec?.release() }
        aec = null
        runCatching { ns?.release() }
        ns = null
        runCatching { agc?.release() }
        agc = null

        audioRecord?.run {
            runCatching { stop() }
            runCatching { release() }
        }
        audioRecord = null
    }

    private fun ensurePlaybackWorker() {
        if (playbackJob?.isActive == true) return
        playbackJob = scope.launch {
            val prevPriority = runCatching { Process.getThreadPriority(Process.myTid()) }.getOrNull()
            runCatching { Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO) }
            try {
                while (isActive) {
                    val chunk = try {
                        withTimeoutOrNull(120L) { playbackQueue.receive() }
                    } catch (_: ClosedReceiveChannelException) {
                        break
                    }
                    if (chunk == null) {
                        val cur = _outputAudioLevel.value
                        if (cur > 0f) {
                            _outputAudioLevel.value = PcmAudioMeter.decayUiLevel(cur)
                        }
                        continue
                    }
                    if (chunk.generation != playbackGeneration.get()) {
                        continue
                    }
                    _outputAudioLevel.value = PcmAudioMeter.computeUiLevel(
                        chunk.pcmBytes,
                        chunk.pcmBytes.size,
                        _outputAudioLevel.value,
                    )
                    val track = ensurePlaybackTrack(chunk.sampleRateHz)
                    synchronized(trackLock) {
                        if (chunk.generation != playbackGeneration.get()) {
                            return@synchronized
                        }
                        if (track.playState != AudioTrack.PLAYSTATE_PLAYING) {
                            runCatching { track.play() }
                        }
                        runCatching { track.write(chunk.pcmBytes, 0, chunk.pcmBytes.size) }
                    }
                }
            } finally {
                _outputAudioLevel.value = 0f
                if (prevPriority != null) {
                    runCatching { Process.setThreadPriority(prevPriority) }
                }
            }
        }
    }

    private fun ensurePlaybackTrack(sampleRateHz: Int): AudioTrack {
        synchronized(trackLock) {
            val existing = audioTrack
            if (existing != null && currentTrackRateHz == sampleRateHz && existing.state == AudioTrack.STATE_INITIALIZED) {
                return existing
            }
            existing?.run {
                runCatching { stop() }
                runCatching { release() }
            }
            val effectiveRate = if (sampleRateHz > 0) sampleRateHz else config.playbackSampleRateHz
            currentTrackRateHz = effectiveRate
            val minBuf = AudioTrack.getMinBufferSize(
                effectiveRate,
                AudioFormat.CHANNEL_OUT_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            val bufferBytes = maxOf(minBuf, 4096)
            val lowLatencyTrack = buildAudioTrack(effectiveRate, bufferBytes, lowLatency = true)
            val track = if (lowLatencyTrack.state == AudioTrack.STATE_INITIALIZED) {
                lowLatencyTrack
            } else {
                runCatching { lowLatencyTrack.release() }
                buildAudioTrack(effectiveRate, bufferBytes, lowLatency = false)
            }
            audioTrack = track
            return track
        }
    }

    private fun buildAudioTrack(sampleRateHz: Int, bufferBytes: Int, lowLatency: Boolean): AudioTrack {
        val builder = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build(),
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(sampleRateHz)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build(),
            )
            .setBufferSizeInBytes(bufferBytes)
            .setTransferMode(AudioTrack.MODE_STREAM)
        if (lowLatency) {
            builder.setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
        }
        return builder.build()
    }

    private fun audioManagerOrNull(): AudioManager? {
        val ctx = appContext ?: return null
        return ctx.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
    }

    private fun requestAudioFocus() {
        val audioManager = audioManagerOrNull() ?: return
        if (previousAudioMode == null) {
            previousAudioMode = audioManager.mode
        }
        if (previousSpeakerphoneOn == null) {
            @Suppress("DEPRECATION")
            previousSpeakerphoneOn = runCatching { audioManager.isSpeakerphoneOn }.getOrNull()
        }
        runCatching { audioManager.mode = AudioManager.MODE_IN_COMMUNICATION }
        val req = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE)
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build(),
            )
            .setOnAudioFocusChangeListener(audioFocusChangeListener, mainHandler)
            .build()
        focusRequest = req
        runCatching { audioManager.requestAudioFocus(req) }
        registerRouteCallbacks(audioManager)
        applyPreferredAudioRoute(audioManager)
    }

    private fun abandonAudioFocus() {
        val audioManager = audioManagerOrNull() ?: return
        unregisterRouteCallbacks(audioManager)
        mutedByAudioFocusLoss = false

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            runCatching { audioManager.clearCommunicationDevice() }
        } else {
            abandonLegacyAudioRoute(audioManager)
        }

        focusRequest?.let { req ->
            runCatching { audioManager.abandonAudioFocusRequest(req) }
            focusRequest = null
        }
        previousAudioMode?.let { prev ->
            runCatching { audioManager.mode = prev }
            previousAudioMode = null
        }
    }

    private fun registerRouteCallbacks(audioManager: AudioManager) {
        if (deviceCallback == null) {
            val cb = object : AudioDeviceCallback() {
                override fun onAudioDevicesAdded(addedDevices: Array<out AudioDeviceInfo>) {
                    if (currentLiveId != null) {
                        applyPreferredAudioRoute(audioManager)
                    } else {
                        _availableAudioRoutes.value = queryAvailableRoutes(audioManager)
                    }
                }

                override fun onAudioDevicesRemoved(removedDevices: Array<out AudioDeviceInfo>) {
                    if (currentLiveId != null) {
                        applyPreferredAudioRoute(audioManager)
                    } else {
                        _availableAudioRoutes.value = queryAvailableRoutes(audioManager)
                    }
                }
            }
            deviceCallback = cb
            runCatching { audioManager.registerAudioDeviceCallback(cb, mainHandler) }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && commDeviceListener == null) {
            val ctx = appContext
            if (ctx != null) {
                val listener = AudioManager.OnCommunicationDeviceChangedListener { device ->
                    mapDeviceInfoToRoute(device)?.let { route ->
                        _activeAudioRoute.value = route
                    }
                }
                commDeviceListener = listener
                runCatching { audioManager.addOnCommunicationDeviceChangedListener(ctx.mainExecutor, listener) }
            }
        }
    }

    private fun unregisterRouteCallbacks(audioManager: AudioManager) {
        deviceCallback?.let { cb ->
            runCatching { audioManager.unregisterAudioDeviceCallback(cb) }
            deviceCallback = null
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            (commDeviceListener as? AudioManager.OnCommunicationDeviceChangedListener)?.let { listener ->
                runCatching { audioManager.removeOnCommunicationDeviceChangedListener(listener) }
            }
            commDeviceListener = null
        }
    }

    private fun applyPreferredAudioRoute(audioManager: AudioManager) {
        val available = queryAvailableRoutes(audioManager)
        _availableAudioRoutes.value = available
        val target = resolveTargetRoute(preferredRoute, available)

        val applied = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            applyCommunicationDeviceApi31(audioManager, target)
        } else {
            applyLegacyAudioRoute(audioManager, target)
        }
        if (applied) {
            _activeAudioRoute.value = target
        }
    }

    private fun queryAvailableRoutes(audioManager: AudioManager): Set<LiveAudioRoute> {
        val routes = mutableSetOf<LiveAudioRoute>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val devices = runCatching { audioManager.availableCommunicationDevices }.getOrDefault(emptyList())
            for (device in devices) {
                mapDeviceInfoToRoute(device)?.let { routes.add(it) }
            }
        } else {
            val devices = runCatching { audioManager.getDevices(AudioManager.GET_DEVICES_OUTPUTS) }.getOrDefault(emptyArray())
            for (device in devices) {
                mapDeviceInfoToRoute(device)?.let { routes.add(it) }
            }
        }
        if (routes.isEmpty()) {
            routes.add(LiveAudioRoute.SPEAKER)
            routes.add(LiveAudioRoute.EARPIECE)
        }
        return routes
    }

    private fun mapDeviceInfoToRoute(device: AudioDeviceInfo?): LiveAudioRoute? {
        if (device == null) return null
        return when {
            device.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> LiveAudioRoute.BLUETOOTH
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && device.type == AudioDeviceInfo.TYPE_BLE_HEADSET -> LiveAudioRoute.BLUETOOTH
            device.type == AudioDeviceInfo.TYPE_HEARING_AID -> LiveAudioRoute.BLUETOOTH
            device.type == AudioDeviceInfo.TYPE_WIRED_HEADSET -> LiveAudioRoute.WIRED_HEADSET
            device.type == AudioDeviceInfo.TYPE_USB_HEADSET -> LiveAudioRoute.WIRED_HEADSET
            device.type == AudioDeviceInfo.TYPE_WIRED_HEADPHONES -> LiveAudioRoute.WIRED_HEADSET
            device.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> LiveAudioRoute.SPEAKER
            device.type == AudioDeviceInfo.TYPE_BUILTIN_EARPIECE -> LiveAudioRoute.EARPIECE
            else -> null
        }
    }

    private fun resolveTargetRoute(preferred: LiveAudioRoute, available: Set<LiveAudioRoute>): LiveAudioRoute {
        if (preferred != LiveAudioRoute.AUTO && preferred in available) {
            return preferred
        }
        return when {
            LiveAudioRoute.BLUETOOTH in available -> LiveAudioRoute.BLUETOOTH
            LiveAudioRoute.WIRED_HEADSET in available -> LiveAudioRoute.WIRED_HEADSET
            LiveAudioRoute.SPEAKER in available -> LiveAudioRoute.SPEAKER
            LiveAudioRoute.EARPIECE in available -> LiveAudioRoute.EARPIECE
            else -> LiveAudioRoute.SPEAKER
        }
    }

    @RequiresApi(Build.VERSION_CODES.S)
    private fun applyCommunicationDeviceApi31(audioManager: AudioManager, target: LiveAudioRoute): Boolean {
        val devices = runCatching { audioManager.availableCommunicationDevices }.getOrDefault(emptyList())
        val match = devices.firstOrNull { mapDeviceInfoToRoute(it) == target } ?: return false
        return runCatching { audioManager.setCommunicationDevice(match) }.getOrDefault(false)
    }

    @Suppress("DEPRECATION")
    private fun applyLegacyAudioRoute(audioManager: AudioManager, target: LiveAudioRoute): Boolean {
        return runCatching {
            when (target) {
                LiveAudioRoute.BLUETOOTH -> {
                    audioManager.isSpeakerphoneOn = false
                    if (!bluetoothScoStarted) {
                        audioManager.startBluetoothSco()
                        bluetoothScoStarted = true
                    }
                    audioManager.isBluetoothScoOn = true
                }

                LiveAudioRoute.WIRED_HEADSET,
                LiveAudioRoute.EARPIECE,
                -> {
                    if (bluetoothScoStarted) {
                        audioManager.isBluetoothScoOn = false
                        audioManager.stopBluetoothSco()
                        bluetoothScoStarted = false
                    }
                    audioManager.isSpeakerphoneOn = false
                }

                LiveAudioRoute.SPEAKER,
                LiveAudioRoute.AUTO,
                -> {
                    if (bluetoothScoStarted) {
                        audioManager.isBluetoothScoOn = false
                        audioManager.stopBluetoothSco()
                        bluetoothScoStarted = false
                    }
                    audioManager.isSpeakerphoneOn = true
                }
            }
            true
        }.getOrDefault(false)
    }

    @Suppress("DEPRECATION")
    private fun abandonLegacyAudioRoute(audioManager: AudioManager) {
        if (bluetoothScoStarted) {
            runCatching { audioManager.isBluetoothScoOn = false }
            runCatching { audioManager.stopBluetoothSco() }
            bluetoothScoStarted = false
        }
        previousSpeakerphoneOn?.let { prev ->
            runCatching { audioManager.isSpeakerphoneOn = prev }
            previousSpeakerphoneOn = null
        }
    }

    override fun close() {
        stopCapture()
        playbackGeneration.incrementAndGet()
        playbackJob?.cancel()
        playbackJob = null
        playbackQueue.close()
        _outputAudioLevel.value = 0f
        synchronized(trackLock) {
            audioTrack?.run {
                runCatching { stop() }
                runCatching { release() }
            }
            audioTrack = null
        }
        scope.cancel()
    }
}
