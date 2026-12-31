import Foundation

public enum LiveAudioRoute: String, Sendable, Equatable, CaseIterable {
    case auto = "AUTO"
    case speaker = "SPEAKER"
    case earpiece = "EARPIECE"
    case bluetooth = "BLUETOOTH"
    case wiredHeadset = "WIRED_HEADSET"
}

public enum LiveVoicePhase: String, Sendable, Equatable {
    case idle = "IDLE"
    case connecting = "CONNECTING"
    case listening = "LISTENING"
    case toolRunning = "TOOL_RUNNING"
    case speaking = "SPEAKING"
    case stopped = "STOPPED"
    case error = "ERROR"
}

public struct LiveCaptionEntry: Sendable, Equatable {
    public let speaker: String // "user" | "assistant"
    public let text: String
    public let isFinal: Bool

    public init(speaker: String, text: String, isFinal: Bool) {
        self.speaker = speaker
        self.text = text
        self.isFinal = isFinal
    }
}

public struct LiveVoiceUiState: Sendable, Equatable {
    public var phase: LiveVoicePhase
    public var liveId: String?
    public var runId: String?
    public var liveArchitecture: String?
    public var audioTransport: String?
    public var interactionStatus: String?
    public var lastTurnCompleteReason: String?
    public var lastUsage: JSONObject?
    public var lastVideoFrame: JSONObject?
    public var resumptionHandle: String?
    public var goAwayWarning: Bool
    public var isMuted: Bool
    public var activeAudioRoute: LiveAudioRoute
    public var availableAudioRoutes: Set<LiveAudioRoute>
    public var captions: [LiveCaptionEntry]
    public var activeToolName: String?
    public var metrics: JSONObject?
    public var errorCode: String?
    public var errorMessage: String?

    public init(
        phase: LiveVoicePhase = .idle,
        liveId: String? = nil,
        runId: String? = nil,
        liveArchitecture: String? = nil,
        audioTransport: String? = nil,
        interactionStatus: String? = nil,
        lastTurnCompleteReason: String? = nil,
        lastUsage: JSONObject? = nil,
        lastVideoFrame: JSONObject? = nil,
        resumptionHandle: String? = nil,
        goAwayWarning: Bool = false,
        isMuted: Bool = false,
        activeAudioRoute: LiveAudioRoute = .speaker,
        availableAudioRoutes: Set<LiveAudioRoute> = [.speaker],
        captions: [LiveCaptionEntry] = [],
        activeToolName: String? = nil,
        metrics: JSONObject? = nil,
        errorCode: String? = nil,
        errorMessage: String? = nil
    ) {
        self.phase = phase
        self.liveId = liveId
        self.runId = runId
        self.liveArchitecture = liveArchitecture
        self.audioTransport = audioTransport
        self.interactionStatus = interactionStatus
        self.lastTurnCompleteReason = lastTurnCompleteReason
        self.lastUsage = lastUsage
        self.lastVideoFrame = lastVideoFrame
        self.resumptionHandle = resumptionHandle
        self.goAwayWarning = goAwayWarning
        self.isMuted = isMuted
        self.activeAudioRoute = activeAudioRoute
        self.availableAudioRoutes = availableAudioRoutes
        self.captions = captions
        self.activeToolName = activeToolName
        self.metrics = metrics
        self.errorCode = errorCode
        self.errorMessage = errorMessage
    }
}

public protocol LiveAudioEngine: Sendable {
    func startCapture(liveId: String, useBinaryTransport: Bool) async throws
    func enqueuePlayback(pcm16Bytes: Data, sampleRateHz: Int)
    func flushPlayback()
    func stopCapture()
    func bargeIn()
    func setMuted(_ muted: Bool)
    func setAudioRoute(_ route: LiveAudioRoute)
    func close()
}

private let fatalLiveAdkErrorCodes: Set<String> = [
    "SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "MAX_TOKENS", "CANCELLED"
]

/// Closed-loop real-time voice session controller unifying WebSocket signaling,
/// full-duplex audio, automatic barge-in flush, tool indicators, and captions.
public final class LiveVoiceSessionController: @unchecked Sendable {
    private let wsClient: ConversationWebSocketClient
    private let audioEngine: LiveAudioEngine
    private let preferBinaryAudio: Bool
    private let lock = NSLock()
    private var _state = LiveVoiceUiState()
    private var stateListeners: [UUID: @Sendable (LiveVoiceUiState) -> Void] = [:]
    private var unsubs: [() -> Void] = []
    private var observing = false
    private var stopping = false
    private var sawConnected = false

    public init(
        wsClient: ConversationWebSocketClient,
        audioEngine: LiveAudioEngine,
        preferBinaryAudio: Bool = true
    ) {
        self.wsClient = wsClient
        self.audioEngine = audioEngine
        self.preferBinaryAudio = preferBinaryAudio
    }

    public var state: LiveVoiceUiState {
        lock.sync { _state }
    }

    @discardableResult
    public func subscribe(_ callback: @escaping @Sendable (LiveVoiceUiState) -> Void) -> () -> Void {
        let id = UUID()
        let snapshot = lock.sync { () -> LiveVoiceUiState in
            stateListeners[id] = callback
            return _state
        }
        callback(snapshot)
        return { [weak self] in
            _ = self?.lock.sync { self?.stateListeners.removeValue(forKey: id) }
        }
    }

    private func updateState(_ mutate: (inout LiveVoiceUiState) -> Void) {
        let (snapshot, listeners) = lock.sync { () -> (LiveVoiceUiState, [@Sendable (LiveVoiceUiState) -> Void]) in
            mutate(&_state)
            return (_state, Array(stateListeners.values))
        }
        for cb in listeners { cb(snapshot) }
    }

    public func start(
        liveId: String? = nil,
        runConfig: JSONObject? = nil,
        resumptionHandle: String? = nil
    ) async throws {
        let handle = (resumptionHandle?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false)
            ? resumptionHandle
            : nil
        lock.sync { stopping = false }
        updateState { s in
            s = LiveVoiceUiState(
                phase: .connecting,
                liveId: liveId,
                resumptionHandle: handle,
                isMuted: s.isMuted,
                activeAudioRoute: s.activeAudioRoute,
                availableAudioRoutes: s.availableAudioRoutes
            )
        }
        startObserving()
        do {
            try await wsClient.connect()
        } catch {
            updateState { s in
                s.phase = .error
                s.errorCode = "WS_CONNECT_ERROR"
                s.errorMessage = error.localizedDescription
            }
            throw error
        }
        let merged = Self.mergeResumptionHandle(runConfig: runConfig, resumptionHandle: handle)
        let transport = preferBinaryAudio ? "binary" : "json_base64"
        _ = await wsClient.liveStart(liveId: liveId, runConfig: merged, audioTransport: transport)
    }

    public func resume(runConfig: JSONObject? = nil) async throws {
        try await start(runConfig: runConfig, resumptionHandle: state.resumptionHandle)
    }

    private func startObserving() {
        let shouldAttach = lock.sync { () -> Bool in
            guard !observing else { return false }
            observing = true
            sawConnected = wsClient.connectionState == .connected
            return true
        }
        guard shouldAttach else { return }

        let u1 = wsClient.onMessage { [weak self] msg in
            self?.handleServerMessage(msg)
        }
        let u2 = wsClient.onError { [weak self] err in
            guard let self else { return }
            self.audioEngine.stopCapture()
            self.audioEngine.flushPlayback()
            self.updateState { s in
                s.phase = .error
                s.errorCode = "WS_TRANSPORT_ERROR"
                s.errorMessage = err.localizedDescription
            }
        }
        let u3 = wsClient.onStateChange { [weak self] wsState in
            guard let self else { return }
            let triggerError = self.lock.sync { () -> Bool in
                if wsState == .connected {
                    self.sawConnected = true
                    return false
                }
                guard self.sawConnected, !self.stopping else { return false }
                let active = self._state.phase == .connecting
                    || self._state.phase == .listening
                    || self._state.phase == .toolRunning
                    || self._state.phase == .speaking
                return active && (wsState == .closed || wsState == .disconnected)
            }
            if triggerError {
                self.audioEngine.stopCapture()
                self.audioEngine.flushPlayback()
                self.updateState { s in
                    s.phase = .error
                    s.errorCode = "WS_CLOSED_UNEXPECTEDLY"
                    s.errorMessage = "WebSocket closed unexpectedly"
                }
            }
        }
        lock.sync { unsubs.append(contentsOf: [u1, u2, u3]) }
    }

    public func handleServerMessage(_ msg: WsServerMessage) {
        switch msg {
        case .liveStarted(let liveId, let runId, _, let arch, let audioTransport):
            lock.sync { stopping = false }
            let defaultTransport = preferBinaryAudio ? "binary" : "json_base64"
            let effTransport = audioTransport ?? defaultTransport
            let useBinary = effTransport == "binary"
            updateState { s in
                s.phase = .listening
                s.liveId = liveId
                s.runId = runId
                s.liveArchitecture = arch
                s.audioTransport = effTransport
                s.errorCode = nil
                s.errorMessage = nil
            }
            Task { [weak self] in
                guard let self else { return }
                do {
                    try await self.audioEngine.startCapture(liveId: liveId, useBinaryTransport: useBinary)
                } catch {
                    _ = await self.wsClient.liveStop(liveId: liveId)
                    self.audioEngine.stopCapture()
                    self.audioEngine.flushPlayback()
                    self.updateState { s in
                        s.phase = .error
                        s.errorCode = "AUDIO_CAPTURE_ERROR"
                        s.errorMessage = error.localizedDescription
                    }
                }
            }

        case .liveAudioFrame(_, let sampleRateHz, let pcmBytes):
            if !pcmBytes.isEmpty {
                updateState { $0.phase = .speaking }
                audioEngine.enqueuePlayback(pcm16Bytes: pcmBytes, sampleRateHz: sampleRateHz)
            }

        case .liveAguiEvent(_, _, _, let event, _):
            handleAguiEvent(event)

        case .liveError(_, _, let code, let message):
            audioEngine.stopCapture()
            audioEngine.flushPlayback()
            updateState { s in
                s.phase = .error
                s.errorCode = code
                s.errorMessage = message
            }

        case .liveStopped(_, let metrics):
            audioEngine.stopCapture()
            updateState { s in
                s.phase = .stopped
                if let metrics { s.metrics = metrics }
                s.activeToolName = nil
            }

        default:
            break
        }
    }

    private func handleAguiEvent(_ event: AguiEvent) {
        switch event {
        case .toolCallStart(_, let name, _, _, _):
            updateState { s in
                s.phase = .toolRunning
                s.activeToolName = name
            }
        case .toolCallEnd:
            updateState { s in
                if s.phase == .toolRunning { s.phase = .listening }
                s.activeToolName = nil
            }
        case .custom(let name, let value, _, _):
            let payload = value?.objectValue ?? [:]
            switch name {
            case "adk_live_audio":
                if let b64 = payload["data_base64"]?.stringValue,
                   let pcm = Data(base64Encoded: b64) {
                    let rate = Self.parseSampleRateHz(payload["mime_type"]?.stringValue, defaultRate: 24_000)
                    updateState { $0.phase = .speaking }
                    audioEngine.enqueuePlayback(pcm16Bytes: pcm, sampleRateHz: rate)
                }
            case "adk_live_interrupted":
                audioEngine.flushPlayback()
                updateState { s in
                    s.phase = .listening
                    s.activeToolName = nil
                    s.interactionStatus = nil
                    if let last = s.captions.last, last.speaker == "assistant", !last.isFinal {
                        s.captions[s.captions.count - 1] = LiveCaptionEntry(speaker: last.speaker, text: last.text, isFinal: true)
                    }
                }
            case "adk_live_interaction_status":
                let status = payload["interaction_status"]?.stringValue
                updateState { s in
                    s.interactionStatus = status
                    if status == "IDLE" && s.phase == .speaking {
                        s.phase = .listening
                    }
                }
            case "adk_live_turn_complete":
                let reason = payload["turn_complete_reason"]?.stringValue
                updateState { s in
                    if let reason, !reason.isEmpty {
                        s.lastTurnCompleteReason = reason
                    }
                    guard s.interactionStatus != "IN_PROGRESS" else { return }
                    s.phase = .listening
                    s.activeToolName = nil
                    s.interactionStatus = nil
                }
            case "adk_live_usage":
                if !payload.isEmpty {
                    updateState { $0.lastUsage = payload }
                }
            case "adk_live_video":
                if !payload.isEmpty {
                    updateState { $0.lastVideoFrame = payload }
                }
            case "adk_live_session_resumption":
                if let handle = payload["new_handle"]?.stringValue ?? payload["newHandle"]?.stringValue,
                   !handle.isEmpty {
                    updateState { $0.resumptionHandle = handle }
                }
            case "adk_live_go_away":
                updateState { $0.goAwayWarning = true }
            case "adk_live_error":
                let code = payload["error_code"]?.stringValue ?? "ADK_LIVE_ERROR"
                let msg = payload["error_message"]?.stringValue ?? "Live model error"
                let isFatal = fatalLiveAdkErrorCodes.contains(code.uppercased())
                if isFatal {
                    audioEngine.stopCapture()
                    audioEngine.flushPlayback()
                }
                updateState { s in
                    if isFatal { s.phase = .error }
                    s.errorCode = code
                    s.errorMessage = msg
                }
            case "adk_live_input_transcription":
                applyCaption(speaker: "user", payload: payload)
            case "adk_live_output_transcription":
                applyCaption(speaker: "assistant", payload: payload)
            default:
                break
            }
        default:
            break
        }
    }

    private func applyCaption(speaker: String, payload: JSONObject) {
        guard let text = payload["text"]?.stringValue, !text.isEmpty else { return }
        let isFinal = payload["is_final"]?.boolValue ?? payload["finished"]?.boolValue ?? false
        let updateMode = payload["update_mode"]?.stringValue ?? "append"
        updateState { s in
            if let last = s.captions.last, last.speaker == speaker, !last.isFinal {
                let merged = updateMode == "replace" ? text : (last.text + text)
                s.captions[s.captions.count - 1] = LiveCaptionEntry(speaker: speaker, text: merged, isFinal: isFinal)
            } else {
                s.captions.append(LiveCaptionEntry(speaker: speaker, text: text, isFinal: isFinal))
            }
        }
    }

    public func sendText(_ text: String) async {
        guard let lid = state.liveId else { return }
        _ = await wsClient.liveInputText(liveId: lid, text: text)
    }

    public func sendImageFrame(_ jpegBytes: Data, mimeType: String = "image/jpeg") async {
        guard let lid = state.liveId else { return }
        _ = await wsClient.liveInputImageFrame(liveId: lid, jpegBytes: jpegBytes, mimeType: mimeType)
    }

    public func updateStateDelta(_ delta: JSONObject) async {
        guard let lid = state.liveId else { return }
        _ = await wsClient.liveInputStateDelta(liveId: lid, stateDelta: delta)
    }

    public func startSpeaking() async {
        guard let lid = state.liveId else { return }
        _ = await wsClient.liveSignal(liveId: lid, activityStart: true)
    }

    public func stopSpeaking() async {
        guard let lid = state.liveId else { return }
        _ = await wsClient.liveSignal(liveId: lid, activityEnd: true)
    }

    public func setMuted(_ muted: Bool) {
        audioEngine.setMuted(muted)
        updateState { $0.isMuted = muted }
    }

    @discardableResult
    public func toggleMute() -> Bool {
        let next = !state.isMuted
        setMuted(next)
        return next
    }

    public func setAudioRoute(_ route: LiveAudioRoute) {
        audioEngine.setAudioRoute(route)
        updateState { $0.activeAudioRoute = route }
    }

    public func bargeIn() {
        audioEngine.bargeIn()
        updateState { $0.phase = .listening }
    }

    public func stop() async {
        lock.sync { stopping = true }
        let lid = state.liveId
        audioEngine.stopCapture()
        audioEngine.flushPlayback()
        var sent = false
        if let lid {
            sent = await wsClient.liveStop(liveId: lid)
        }
        if lid == nil || !sent {
            updateState { s in
                s.phase = .stopped
                s.activeToolName = nil
            }
        }
    }

    public func close() async {
        await stop()
        let toUnsub = lock.sync { () -> [() -> Void] in
            let copy = unsubs
            unsubs.removeAll()
            observing = false
            return copy
        }
        for u in toUnsub { u() }
        audioEngine.close()
        await wsClient.close()
    }

    public static func mergeResumptionHandle(runConfig: JSONObject?, resumptionHandle: String?) -> JSONObject? {
        guard let handle = resumptionHandle?.trimmingCharacters(in: .whitespacesAndNewlines), !handle.isEmpty else {
            return runConfig
        }
        var result = runConfig ?? [:]
        if var existing = result["session_resumption"]?.objectValue {
            if existing["handle"] == nil {
                existing["handle"] = .string(handle)
            }
            result["session_resumption"] = .object(existing)
        } else {
            result["session_resumption"] = .object(["handle": .string(handle)])
        }
        return result
    }

    private static func parseSampleRateHz(_ mimeType: String?, defaultRate: Int) -> Int {
        guard let mimeType else { return defaultRate }
        for part in mimeType.lowercased().split(separator: ";").dropFirst() {
            let pair = part.split(separator: "=", maxSplits: 1)
            if pair.count == 2,
               pair[0].trimmingCharacters(in: .whitespaces) == "rate",
               let parsed = Int(pair[1].trimmingCharacters(in: .whitespaces)),
               parsed > 0 {
                return parsed
            }
        }
        return defaultRate
    }
}
