// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "SaasAgentSDK",
    platforms: [
        .iOS(.v15),
        .macOS(.v12),
    ],
    products: [
        .library(name: "SaasAgentCore", targets: ["SaasAgentCore"]),
        .library(name: "SaasAgentApple", targets: ["SaasAgentApple"]),
        .library(name: "SaasAgentSDK", targets: ["SaasAgentCore", "SaasAgentApple"]),
    ],
    targets: [
        .target(
            name: "SaasAgentCore",
            dependencies: [],
            path: "Sources/SaasAgentCore"
        ),
        .target(
            name: "SaasAgentApple",
            dependencies: ["SaasAgentCore"],
            path: "Sources/SaasAgentApple"
        ),
        .testTarget(
            name: "SaasAgentCoreTests",
            dependencies: ["SaasAgentCore", "SaasAgentApple"],
            path: "Tests/SaasAgentCoreTests"
        ),
    ]
)
