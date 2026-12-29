import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

public enum WsConnectionState: String, Sendable, Equatable {
    case disconnected = "DISCONNECTED"
    case connecting = "CONNECTING"
    case connected = "CONNECTED"
    case closed = "CLOSED"
}

public enum WsServerMessage: Sendable, Equatable {
    case runCreated(runId: String, conversationId: String, status: String)
    case aguiEvent(runId: String, seq: Int, event: AguiEvent)
    case runStatus(runId: String, status: String)
    case liveStarted(liveId: String, runId: String, conversationId: String, liveArchitecture: String?, audioTransport: String?)
    case liveAguiEvent(liveId: String, runId: String, seq: Int, event: AguiEvent, ephemeral: Bool)
    case liveAudioFrame(liveId: String, sampleRateHz: Int, pcmBytes: Data)
    case liveStopped(liveId: String, metrics: JSONObject?)
    case liveError(liveId: String, runId: String?, code: String, message: String)
    case unknown(rawType: String, raw: JSONObject)
}

public struct DecodedLiveAudioFrame: Sendable, Equatable {
    public let kind: UInt8
    public let sampleRateHz: Int
    public let liveId: String
    public let pcmBytes: Data
}

/// Exact 8-byte big-endian binary WebSocket frame codec matching `ws.py`, TS, Android, and Python SDKs.
/// Layout: `[version:1B=1][kind:1B][sample_rate_hz:4B][live_id_len:2B][live_id UTF-8][pcm]`
public enum LiveAudioBinaryFrame {
    public static let version: UInt8 = 1
    public static let kindClientAudio: UInt8 = 1
    public static let kindAgentAudio: UInt8 = 2
    public static let headerBytes = 8

    public static func encode(
        kind: UInt8,
        sampleRateHz: Int,
        liveId: String,
        pcmBytes: Data
    ) throws -> Data {
        let liveIdData = Data(liveId.utf8)
        guard liveIdData.count <= 65535 else {
            throw SaasAgentError.protocolError("liveId exceeds uint16 length limit")
        }
        guard sampleRateHz > 0 else {
            throw SaasAgentError.protocolError("sampleRateHz must be positive")
        }
        let rate = UInt32(sampleRateHz)
        let len = UInt16(liveIdData.count)
        var out = Data(capacity: headerBytes + liveIdData.count + pcmBytes.count)
        out.append(version)
        out.append(kind)
        out.append(UInt8((rate >> 24) & 0xff))
        out.append(UInt8((rate >> 16) & 0xff))
        out.append(UInt8((rate >> 8) & 0xff))
        out.append(UInt8(rate & 0xff))
        out.append(UInt8((len >> 8) & 0xff))
        out.append(UInt8(len & 0xff))
        out.append(liveIdData)
        out.append(pcmBytes)
        return out
    }

    public static func decode(_ data: Data) throws -> DecodedLiveAudioFrame {
        guard data.count >= headerBytes else {
            throw SaasAgentError.protocolError("Binary live audio frame shorter than 8-byte header")
        }
        let bytes = Array(data)
        let ver = bytes[0]
        guard ver == version else {
            throw SaasAgentError.protocolError("Unsupported binary live audio frame version: \(ver)")
        }
        let kind = bytes[1]
        guard kind == kindClientAudio || kind == kindAgentAudio else {
            throw SaasAgentError.protocolError("Unsupported binary live audio frame kind: \(kind)")
        }
        let rate = (UInt32(bytes[2]) << 24)
            | (UInt32(bytes[3]) << 16)
            | (UInt32(bytes[4]) << 8)
            | UInt32(bytes[5])
        guard rate > 0 else {
            throw SaasAgentError.protocolError("Invalid sampleRateHz: \(rate)")
        }
        let liveIdLen = (Int(bytes[6]) << 8) | Int(bytes[7])
        guard bytes.count >= headerBytes + liveIdLen else {
            throw SaasAgentError.protocolError("Binary live audio frame truncated inside liveId")
        }
        let liveIdBytes = Data(bytes[headerBytes..<(headerBytes + liveIdLen)])
        guard let liveId = String(data: liveIdBytes, encoding: .utf8) else {
            throw SaasAgentError.protocolError("Invalid UTF-8 liveId in binary frame")
        }
        let pcmBytes = Data(bytes[(headerBytes + liveIdLen)...])
        return DecodedLiveAudioFrame(
            kind: kind,
            sampleRateHz: Int(rate),
            liveId: liveId,
            pcmBytes: pcmBytes
        )
    }
}

public enum WebSocketPayload: Sendable {
    case text(String)
    case binary(Data)
}

public protocol WebSocketConnection: Sendable {
    func send(_ payload: WebSocketPayload) async throws
    func receive() async throws -> WebSocketPayload?
    func close() async
}

public protocol WebSocketConnector: Sendable {
    func connect(url: URL, protocols: [String]) async throws -> WebSocketConnection
}

#if canImport(Darwin)
@available(iOS 15.0, macOS 12.0, *)
public final class URLSessionWebSocketConnection: WebSocketConnection, @unchecked Sendable {
    private let task: URLSessionWebSocketTask

    public init(task: URLSessionWebSocketTask) {
        self.task = task
    }

    public func send(_ payload: WebSocketPayload) async throws {
        switch payload {
        case .text(let s):
            try await task.send(.string(s))
        case .binary(let d):
            try await task.send(.data(d))
        }
    }

    public func receive() async throws -> WebSocketPayload? {
        let msg = try await task.receive()
        switch msg {
        case .string(let s): return .text(s)
        case .data(let d): return .binary(d)
        @unknown default: return nil
        }
    }

    public func close() async {
        task.cancel(with: .normalClosure, reason: nil)
    }
}

@available(iOS 15.0, macOS 12.0, *)
public final class URLSessionWebSocketConnector: WebSocketConnector, @unchecked Sendable {
    private let session: URLSession

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public func connect(url: URL, protocols: [String]) async throws -> WebSocketConnection {
        let task = session.webSocketTask(with: url, protocols: protocols)
        task.resume()
        return URLSessionWebSocketConnection(task: task)
    }
}
#endif

public final class ConversationWebSocketClient: @unchecked Sendable {
    public let conversationId: String
    private let httpClient: SaasAgentHTTPClient
    private let connector: WebSocketConnector?
    private let lock = NSLock()
    private var connection: WebSocketConnection?
    private var readerTask: Task<Void, Never>?
    private var state: WsConnectionState = .disconnected
    private var messageListeners: [UUID: @Sendable (WsServerMessage) -> Void] = [:]
    private var errorListeners: [UUID: @Sendable (Error) -> Void] = [:]
    private var stateListeners: [UUID: @Sendable (WsConnectionState) -> Void] = [:]

    public init(
        httpClient: SaasAgentHTTPClient,
        conversationId: String,
        connector: WebSocketConnector? = nil
    ) {
        self.httpClient = httpClient
        self.conversationId = conversationId
        if let connector {
            self.connector = connector
        } else {
            #if canImport(Darwin)
            if #available(iOS 15.0, macOS 12.0, *) {
                self.connector = URLSessionWebSocketConnector()
            } else {
                self.connector = nil
            }
            #else
            self.connector = nil
            #endif
        }
    }

    public var connectionState: WsConnectionState {
        lock.sync { state }
    }

    private func setState(_ next: WsConnectionState) {
        let listeners: [@Sendable (WsConnectionState) -> Void] = lock.sync {
            guard state != next else { return [] }
            state = next
            return Array(stateListeners.values)
        }
        for cb in listeners { cb(next) }
    }

    @discardableResult
    public func onMessage(_ callback: @escaping @Sendable (WsServerMessage) -> Void) -> () -> Void {
        let id = UUID()
        lock.sync { messageListeners[id] = callback }
        return { [weak self] in
            _ = self?.lock.sync { self?.messageListeners.removeValue(forKey: id) }
        }
    }

    @discardableResult
    public func onError(_ callback: @escaping @Sendable (Error) -> Void) -> () -> Void {
        let id = UUID()
        lock.sync { errorListeners[id] = callback }
        return { [weak self] in
            _ = self?.lock.sync { self?.errorListeners.removeValue(forKey: id) }
        }
    }

    @discardableResult
    public func onStateChange(_ callback: @escaping @Sendable (WsConnectionState) -> Void) -> () -> Void {
        let id = UUID()
        lock.sync { stateListeners[id] = callback }
        return { [weak self] in
            _ = self?.lock.sync { self?.stateListeners.removeValue(forKey: id) }
        }
    }

    private func emitMessage(_ msg: WsServerMessage) {
        let listeners = lock.sync { Array(messageListeners.values) }
        for cb in listeners { cb(msg) }
    }

    private func emitError(_ err: Error) {
        let listeners = lock.sync { Array(errorListeners.values) }
        for cb in listeners { cb(err) }
    }

    public func connect() async throws {
        if connectionState == .connected { return }
        guard let connector else {
            throw SaasAgentError.network("WebSocket connector is unavailable on this platform")
        }
        setState(.connecting)
        do {
            let ticketResp: WsTicketResponse = try await httpClient.postEmptyJSON("/v1/auth/ws-ticket")
            let wsBase = Self.toWebSocketURL(httpClient.baseUrl)
            guard let url = URL(string: "\(wsBase)/v1/ws/conversations/\(conversationId)") else {
                throw SaasAgentError.protocolError("Invalid WebSocket URL")
            }
            let conn = try await connector.connect(url: url, protocols: ["ticket.\(ticketResp.ticket)"])
            lock.sync { connection = conn }
            setState(.connected)
            let task = Task<Void, Never> { [weak self] in
                await self?.readLoop(conn)
            }
            lock.sync { readerTask = task }
        } catch {
            setState(.disconnected)
            throw error
        }
    }

    private func readLoop(_ conn: WebSocketConnection) async {
        do {
            while !Task.isCancelled {
                guard let payload = try await conn.receive() else { break }
                switch payload {
                case .text(let raw):
                    do {
                        emitMessage(try Self.parseServerMessage(raw))
                    } catch {
                        emitError(SaasAgentError.protocolError("Invalid WS message: \(error.localizedDescription)"))
                    }
                case .binary(let data):
                    do {
                        emitMessage(try Self.parseBinaryMessage(data))
                    } catch {
                        emitError(SaasAgentError.protocolError("Invalid WS binary frame: \(error.localizedDescription)"))
                    }
                }
            }
        } catch {
            if !Task.isCancelled {
                emitError(SaasAgentError.network("WebSocket transport error: \(error.localizedDescription)"))
            }
        }
        lock.sync { connection = nil }
        if connectionState != .closed {
            setState(.closed)
        }
    }

    public func sendJSON(_ object: JSONObject) async -> Bool {
        guard let conn = lock.sync({ connection }), connectionState == .connected else { return false }
        let jsonStr = JSONValue.object(object).toJSONString()
        do {
            try await conn.send(.text(jsonStr))
            return true
        } catch {
            emitError(SaasAgentError.network(error.localizedDescription))
            return false
        }
    }

    public func sendBytes(_ data: Data) async -> Bool {
        guard let conn = lock.sync({ connection }), connectionState == .connected else { return false }
        do {
            try await conn.send(.binary(data))
            return true
        } catch {
            emitError(SaasAgentError.network(error.localizedDescription))
            return false
        }
    }

    @discardableResult
    public func startRun(
        message: String? = nil,
        aguiInput: RunAgentInput? = nil,
        autoResumeOnCrash: Bool = false,
        afterSeq: Int = 0
    ) async -> Bool {
        var payload: JSONObject = [
            "action": .string("start_run"),
            "auto_resume_on_crash": .bool(autoResumeOnCrash),
            "after_seq": .number(Double(afterSeq)),
        ]
        if let message { payload["message"] = .string(message) }
        if let aguiInput,
           let encoded = try? JSONEncoder().encode(aguiInput),
           let str = String(data: encoded, encoding: .utf8),
           let obj = try? JSONValue.from(jsonString: str) {
            payload["agui_input"] = obj
        }
        return await sendJSON(payload)
    }

    @discardableResult
    public func subscribeRun(runId: String, afterSeq: Int = 0) async -> Bool {
        await sendJSON([
            "action": .string("subscribe_run"),
            "run_id": .string(runId),
            "after_seq": .number(Double(afterSeq)),
        ])
    }

    @discardableResult
    public func cancelRun(runId: String) async -> Bool {
        await sendJSON([
            "action": .string("cancel_run"),
            "run_id": .string(runId),
        ])
    }

    @discardableResult
    public func resumeRun(runId: String, confirmed: Bool = true, payload: JSONObject = [:]) async -> Bool {
        await sendJSON([
            "action": .string("resume_run"),
            "run_id": .string(runId),
            "confirmed": .bool(confirmed),
            "payload": .object(payload),
        ])
    }

    @discardableResult
    public func liveStart(
        liveId: String? = nil,
        runConfig: JSONObject? = nil,
        audioTransport: String? = nil
    ) async -> Bool {
        var msg: JSONObject = ["action": .string("live_start")]
        if let liveId { msg["live_id"] = .string(liveId) }
        if let runConfig { msg["run_config"] = .object(runConfig) }
        if let audioTransport { msg["audio_transport"] = .string(audioTransport) }
        return await sendJSON(msg)
    }

    @discardableResult
    public func liveInputBinaryPcm(liveId: String, pcmBytes: Data, sampleRateHz: Int = 16_000) async -> Bool {
        guard let frame = try? LiveAudioBinaryFrame.encode(
            kind: LiveAudioBinaryFrame.kindClientAudio,
            sampleRateHz: sampleRateHz,
            liveId: liveId,
            pcmBytes: pcmBytes
        ) else { return false }
        return await sendBytes(frame)
    }

    @discardableResult
    public func liveInputRealtimeBytes(liveId: String, bytes: Data, mimeType: String = "audio/pcm") async -> Bool {
        await sendJSON([
            "action": .string("live_input"),
            "live_id": .string(liveId),
            "mime_type": .string(mimeType),
            "blob_base64": .string(bytes.base64EncodedString()),
        ])
    }

    @discardableResult
    public func liveInputText(liveId: String, text: String, partial: Bool = false) async -> Bool {
        await sendJSON([
            "action": .string("live_input"),
            "live_id": .string(liveId),
            "text": .string(text),
            "partial": .bool(partial),
        ])
    }

    @discardableResult
    public func liveInputImageFrame(liveId: String, jpegBytes: Data, mimeType: String = "image/jpeg") async -> Bool {
        await liveInputRealtimeBytes(liveId: liveId, bytes: jpegBytes, mimeType: mimeType)
    }

    @discardableResult
    public func liveInputStateDelta(liveId: String, stateDelta: JSONObject) async -> Bool {
        await sendJSON([
            "action": .string("live_input"),
            "live_id": .string(liveId),
            "state_delta": .object(stateDelta),
        ])
    }

    @discardableResult
    public func liveSignal(
        liveId: String,
        activityStart: Bool = false,
        activityEnd: Bool = false,
        audioStreamEnd: Bool = false
    ) async -> Bool {
        var msg: JSONObject = [
            "action": .string("live_input"),
            "live_id": .string(liveId),
        ]
        if activityStart { msg["activity_start"] = .bool(true) }
        if activityEnd { msg["activity_end"] = .bool(true) }
        if audioStreamEnd { msg["audio_stream_end"] = .bool(true) }
        return await sendJSON(msg)
    }

    @discardableResult
    public func liveStop(liveId: String) async -> Bool {
        await sendJSON([
            "action": .string("live_stop"),
            "live_id": .string(liveId),
        ])
    }

    public func close() async {
        let (conn, task) = lock.sync { () -> (WebSocketConnection?, Task<Void, Never>?) in
            let c = connection
            let t = readerTask
            connection = nil
            readerTask = nil
            return (c, t)
        }
        task?.cancel()
        if let conn {
            await conn.close()
        }
        setState(.closed)
    }

    public static func toWebSocketURL(_ httpUrl: String) -> String {
        if httpUrl.hasPrefix("https://") {
            return "wss://" + httpUrl.dropFirst("https://".count)
        }
        if httpUrl.hasPrefix("http://") {
            return "ws://" + httpUrl.dropFirst("http://".count)
        }
        return httpUrl
    }

    public static func parseServerMessage(_ raw: String) throws -> WsServerMessage {
        guard let obj = (try JSONValue.from(jsonString: raw)).objectValue else {
            return .unknown(rawType: "", raw: [:])
        }
        let type = obj["type"]?.stringValue ?? ""
        switch type {
        case "run_created":
            return .runCreated(
                runId: obj["run_id"]?.stringValue ?? "",
                conversationId: obj["conversation_id"]?.stringValue ?? "",
                status: obj["status"]?.stringValue ?? ""
            )
        case "agui_event":
            return .aguiEvent(
                runId: obj["run_id"]?.stringValue ?? "",
                seq: obj["seq"]?.intValue ?? 0,
                event: AguiEventParser.parse(object: obj["event"]?.objectValue ?? [:])
            )
        case "run_status":
            return .runStatus(
                runId: obj["run_id"]?.stringValue ?? "",
                status: obj["status"]?.stringValue ?? ""
            )
        case "live_started":
            return .liveStarted(
                liveId: obj["live_id"]?.stringValue ?? "",
                runId: obj["run_id"]?.stringValue ?? "",
                conversationId: obj["conversation_id"]?.stringValue ?? "",
                liveArchitecture: obj["live_architecture"]?.stringValue,
                audioTransport: obj["audio_transport"]?.stringValue
            )
        case "live_agui_event":
            return .liveAguiEvent(
                liveId: obj["live_id"]?.stringValue ?? "",
                runId: obj["run_id"]?.stringValue ?? "",
                seq: obj["seq"]?.intValue ?? 0,
                event: AguiEventParser.parse(object: obj["event"]?.objectValue ?? [:]),
                ephemeral: obj["ephemeral"]?.boolValue == true
            )
        case "live_stopped":
            return .liveStopped(
                liveId: obj["live_id"]?.stringValue ?? "",
                metrics: obj["metrics"]?.objectValue
            )
        case "live_error":
            return .liveError(
                liveId: obj["live_id"]?.stringValue ?? "",
                runId: obj["run_id"]?.stringValue,
                code: obj["code"]?.stringValue ?? "",
                message: obj["message"]?.stringValue ?? ""
            )
        default:
            return .unknown(rawType: type, raw: obj)
        }
    }

    public static func parseBinaryMessage(_ data: Data) throws -> WsServerMessage {
        let decoded = try LiveAudioBinaryFrame.decode(data)
        return .liveAudioFrame(
            liveId: decoded.liveId,
            sampleRateHz: decoded.sampleRateHz,
            pcmBytes: decoded.pcmBytes
        )
    }
}
