import Foundation
import SaasAgentCore
#if canImport(AVFoundation)
import AVFoundation
#endif

public struct LiveAudioConfig: Sendable, Equatable {
    public let captureSampleRateHz: Int
    public let playbackSampleRateHz: Int
    public let frameBufferSize: UInt32

    public init(
        captureSampleRateHz: Int = 16_000,
        playbackSampleRateHz: Int = 24_000,
        frameBufferSize: UInt32 = 1024
    ) {
        self.captureSampleRateHz = captureSampleRateHz
        self.playbackSampleRateHz = playbackSampleRateHz
        self.frameBufferSize = frameBufferSize
    }
}

/// Full-duplex `AVAudioEngine`-backed `LiveAudioEngine` for iOS 15+ and macOS 12+.
/// Compiles as a safe no-op stub on Linux where AVFoundation is unavailable.
public final class AppleLiveAudioEngine: LiveAudioEngine, @unchecked Sendable {
    private let wsClient: ConversationWebSocketClient
    private let config: LiveAudioConfig
    private let lock = NSLock()
    private var isMuted = false
    private var activeRoute: LiveAudioRoute = .speaker
    private var inputLevel: Double = 0
    private var outputLevel: Double = 0
    private var activeLiveId: String?
    private var useBinary = true

    #if canImport(AVFoundation)
    private let engine = AVAudioEngine()
    private let playerNode = AVAudioPlayerNode()
    private var playbackFormat: AVAudioFormat?
    private var converter: AVAudioConverter?
    #endif

    public init(wsClient: ConversationWebSocketClient, config: LiveAudioConfig = LiveAudioConfig()) {
        self.wsClient = wsClient
        self.config = config
    }

    public var inputAudioLevel: Double { lock.sync { inputLevel } }
    public var outputAudioLevel: Double { lock.sync { outputLevel } }

    public func startCapture(liveId: String, useBinaryTransport: Bool) async throws {
        lock.sync {
            activeLiveId = liveId
            useBinary = useBinaryTransport
        }
        #if canImport(AVFoundation)
        #if os(iOS)
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(
            .playAndRecord,
            mode: .voiceChat,
            options: [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP]
        )
        try session.setActive(true)
        #endif

        let inputNode = engine.inputNode
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard let targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Double(config.captureSampleRateHz),
            channels: 1,
            interleaved: true
        ) else {
            throw SaasAgentError.protocolError("Failed to create PCM16 capture format")
        }
        let conv = AVAudioConverter(from: hwFormat, to: targetFormat)
        lock.sync { converter = conv }

        if !engine.attachedNodes.contains(playerNode) {
            engine.attach(playerNode)
        }
        let playFmt = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: Double(config.playbackSampleRateHz),
            channels: 1,
            interleaved: false
        )
        lock.sync { playbackFormat = playFmt }
        if let playFmt {
            engine.connect(playerNode, to: engine.mainMixerNode, format: playFmt)
        }

        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: config.frameBufferSize, format: hwFormat) { [weak self] buffer, _ in
            guard let self else { return }
            self.handleCapturedBuffer(buffer, targetFormat: targetFormat)
        }

        if !engine.isRunning {
            try engine.start()
        }
        if !playerNode.isPlaying {
            playerNode.play()
        }
        #else
        throw SaasAgentError.network("AVAudioEngine is unavailable on this platform")
        #endif
    }

    #if canImport(AVFoundation)
    private func handleCapturedBuffer(_ buffer: AVAudioPCMBuffer, targetFormat: AVAudioFormat) {
        let (lid, binary, muted, conv) = lock.sync { (activeLiveId, useBinary, isMuted, converter) }
        guard let lid, !muted, let conv else { return }

        let ratio = targetFormat.sampleRate / buffer.format.sampleRate
        let outFrames = AVAudioFrameCount(Double(buffer.frameLength) * ratio + 16)
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outFrames) else { return }

        var error: NSError?
        var provided = false
        conv.convert(to: outBuf, error: &error) { _, outStatus in
            if provided {
                outStatus.pointee = .noDataNow
                return nil
            }
            provided = true
            outStatus.pointee = .haveData
            return buffer
        }
        guard error == nil, outBuf.frameLength > 0, let channel = outBuf.int16ChannelData?[0] else { return }
        let byteCount = Int(outBuf.frameLength) * 2
        let pcmData = Data(bytes: channel, count: byteCount)

        lock.sync {
            inputLevel = PcmAudioMeter.computeUiLevel(pcmData, previousLevel: inputLevel)
        }

        Task { [weak self] in
            guard let self else { return }
            if binary {
                _ = await self.wsClient.liveInputBinaryPcm(
                    liveId: lid,
                    pcmBytes: pcmData,
                    sampleRateHz: self.config.captureSampleRateHz
                )
            } else {
                _ = await self.wsClient.liveInputRealtimeBytes(
                    liveId: lid,
                    bytes: pcmData,
                    mimeType: "audio/pcm;rate=\(self.config.captureSampleRateHz)"
                )
            }
        }
    }
    #endif

    public func enqueuePlayback(pcm16Bytes: Data, sampleRateHz: Int) {
        lock.sync {
            outputLevel = PcmAudioMeter.computeUiLevel(pcm16Bytes, previousLevel: outputLevel)
        }
        #if canImport(AVFoundation)
        guard let playFmt = lock.sync({ playbackFormat }) else { return }
        let sampleCount = pcm16Bytes.count / 2
        guard sampleCount > 0,
              let pcmBuf = AVAudioPCMBuffer(pcmFormat: playFmt, frameCapacity: AVAudioFrameCount(sampleCount)),
              let dst = pcmBuf.floatChannelData?[0] else { return }
        pcmBuf.frameLength = AVAudioFrameCount(sampleCount)
        pcm16Bytes.withUnsafeBytes { raw in
            guard let ptr = raw.baseAddress?.assumingMemoryBound(to: Int16.self) else { return }
            for i in 0..<sampleCount {
                dst[i] = Float(Int16(littleEndian: ptr[i])) / 32768.0
            }
        }
        if !playerNode.isPlaying {
            playerNode.play()
        }
        playerNode.scheduleBuffer(pcmBuf, completionHandler: nil)
        #endif
    }

    public func flushPlayback() {
        lock.sync { outputLevel = 0 }
        #if canImport(AVFoundation)
        playerNode.stop()
        if engine.isRunning {
            playerNode.play()
        }
        #endif
    }

    public func stopCapture() {
        lock.sync {
            activeLiveId = nil
            inputLevel = 0
        }
        #if canImport(AVFoundation)
        engine.inputNode.removeTap(onBus: 0)
        #endif
    }

    public func bargeIn() {
        flushPlayback()
    }

    public func setMuted(_ muted: Bool) {
        lock.sync { isMuted = muted }
    }

    public func setAudioRoute(_ route: LiveAudioRoute) {
        lock.sync { activeRoute = route }
        #if canImport(AVFoundation) && os(iOS)
        let session = AVAudioSession.sharedInstance()
        switch route {
        case .speaker:
            try? session.overrideOutputAudioPort(.speaker)
        case .earpiece, .auto, .bluetooth, .wiredHeadset:
            try? session.overrideOutputAudioPort(.none)
        }
        #endif
    }

    public func close() {
        stopCapture()
        flushPlayback()
        #if canImport(AVFoundation)
        if engine.isRunning {
            engine.stop()
        }
        #endif
    }
}
