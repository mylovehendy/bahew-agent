import Foundation
import SaasAgentCore
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// High-level Apple client wrapping Keychain token storage, atomic file checkpoints,
/// `NWPathMonitor` reachability, attachment preprocessing, and `AVAudioEngine` Live voice.
public final class SaasAgentAppleClient: Sendable {
    public let client: SaasAgentClient
    public let attachments: AppleAttachmentProcessor
    public let tokenStore: KeychainTokenStore
    public let checkpointStore: FileRunCheckpointStore
    public let networkMonitor: AppleNetworkMonitor

    init(
        client: SaasAgentClient,
        attachments: AppleAttachmentProcessor,
        tokenStore: KeychainTokenStore,
        checkpointStore: FileRunCheckpointStore,
        networkMonitor: AppleNetworkMonitor
    ) {
        self.client = client
        self.attachments = attachments
        self.tokenStore = tokenStore
        self.checkpointStore = checkpointStore
        self.networkMonitor = networkMonitor
    }

    public func openLiveVoiceSession(
        conversationId: String,
        audioConfig: LiveAudioConfig = LiveAudioConfig(),
        preferBinaryAudio: Bool = true
    ) -> LiveVoiceSessionController {
        let ws = client.openWebSocket(conversationId: conversationId)
        let audio = AppleLiveAudioEngine(wsClient: ws, config: audioConfig)
        return LiveVoiceSessionController(
            wsClient: ws,
            audioEngine: audio,
            preferBinaryAudio: preferBinaryAudio
        )
    }

    public func close() {
        networkMonitor.close()
    }
}

public enum SaasAgentApple {
    public static func create(
        baseUrl: String,
        authOptions: RuntimeAuthOptions = RuntimeAuthOptions(),
        resiliencePolicy: ResiliencePolicy = ResiliencePolicy(),
        attachmentOptions: AppleAttachmentOptions = AppleAttachmentOptions(),
        checkpointFileURL: URL? = nil,
        keychainService: String = "com.saasagent.sdk.auth",
        transport: HTTPTransport = URLSessionHTTPTransport(),
        wsConnector: WebSocketConnector? = nil
    ) -> SaasAgentAppleClient {
        let tokenStore = KeychainTokenStore(service: keychainService)
        let checkpointStore = FileRunCheckpointStore(
            fileURL: checkpointFileURL ?? FileRunCheckpointStore.defaultURL()
        )
        let networkMonitor = AppleNetworkMonitor()

        let cfg = SaasAgentConfig(
            baseUrl: baseUrl,
            tokenStore: tokenStore,
            checkpointStore: checkpointStore,
            networkMonitor: networkMonitor,
            authOptions: authOptions,
            resiliencePolicy: resiliencePolicy,
            transport: transport,
            wsConnector: wsConnector
        )
        let core = SaasAgentClient(config: cfg)
        let attachments = AppleAttachmentProcessor(client: core, options: attachmentOptions)
        return SaasAgentAppleClient(
            client: core,
            attachments: attachments,
            tokenStore: tokenStore,
            checkpointStore: checkpointStore,
            networkMonitor: networkMonitor
        )
    }
}
