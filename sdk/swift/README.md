# `SaasAgentSDK` (Swift for iOS 15+ & macOS 12+)

Official zero-third-party-dependency Swift Package Manager SDK for Universal AI Agent Server.

- **`SaasAgentCore`**: Cross-platform (iOS, macOS, Linux) REST client, single-flight token rotation, AG-UI 1.0 parser & reducer, RFC 6902 JSON Patch, A2UI v1.0/v0.9 engine, resilient decoupled Run controller, WebSocket ticket auth, 8-byte binary PCM16 frame codec, Live BIDI voice controller, and pure-Swift HMAC-SHA256 webhook verifier.
- **`SaasAgentApple`**: Native Apple adapters (`KeychainTokenStore`, atomic `FileRunCheckpointStore`, `AppleNetworkMonitor` via `NWPathMonitor`, `AppleAttachmentProcessor`, `AppleLiveAudioEngine` via `AVAudioEngine`, and `SaasAgentApple.create(...)`).

See [INTEGRATION.md](INTEGRATION.md) for SwiftUI and iOS/macOS setup examples.

## Testing

```bash
cd sdk/swift
swift test
```
