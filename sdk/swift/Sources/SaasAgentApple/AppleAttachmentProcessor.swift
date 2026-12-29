import Foundation
import SaasAgentCore

#if canImport(UniformTypeIdentifiers)
import UniformTypeIdentifiers
#endif
#if canImport(ImageIO) && canImport(CoreGraphics)
import CoreGraphics
import ImageIO
#endif

public struct AppleAttachmentOptions: Sendable {
    public let maxUploadBytes: Int
    public let maxImageDimension: Int
    public let jpegCompressionQuality: Double

    public init(
        maxUploadBytes: Int = 10 * 1024 * 1024,
        maxImageDimension: Int = 2048,
        jpegCompressionQuality: Double = 0.85
    ) {
        self.maxUploadBytes = maxUploadBytes
        self.maxImageDimension = maxImageDimension
        self.jpegCompressionQuality = jpegCompressionQuality
    }
}

/// Validates size limits, infers MIME types, optionally resizes large images, and uploads to `/v1/files`.
public final class AppleAttachmentProcessor: Sendable {
    private let client: SaasAgentClient
    private let options: AppleAttachmentOptions

    public init(client: SaasAgentClient, options: AppleAttachmentOptions = AppleAttachmentOptions()) {
        self.client = client
        self.options = options
    }

    public func upload(
        fileURL: URL,
        purpose: String = "attachment",
        metadata: JSONObject? = nil
    ) async throws -> FileMetadata {
        let rawData = try Data(contentsOf: fileURL)
        let filename = fileURL.lastPathComponent
        let mimeType = inferMimeType(for: fileURL)
        return try await upload(
            data: rawData,
            filename: filename,
            contentType: mimeType,
            purpose: purpose,
            metadata: metadata
        )
    }

    public func upload(
        data: Data,
        filename: String,
        contentType: String,
        purpose: String = "attachment",
        metadata: JSONObject? = nil
    ) async throws -> FileMetadata {
        var finalData = data
        var finalType = contentType

        #if canImport(ImageIO) && canImport(CoreGraphics)
        if contentType.hasPrefix("image/") && contentType != "image/gif",
           let resized = Self.downscaleImageIfNeeded(
               data: data,
               maxDimension: options.maxImageDimension,
               quality: options.jpegCompressionQuality
           ) {
            finalData = resized
            finalType = "image/jpeg"
        }
        #endif

        guard !finalData.isEmpty else {
            throw SaasAgentError.apiError(statusCode: 400, code: "EMPTY_FILE", message: "Uploaded file must not be empty")
        }
        guard finalData.count <= options.maxUploadBytes else {
            throw SaasAgentError.apiError(
                statusCode: 400,
                code: "FILE_TOO_LARGE",
                message: "File exceeds maxUploadBytes (\(finalData.count) > \(options.maxUploadBytes))"
            )
        }

        return try await client.files.upload(
            filename: filename,
            contentType: finalType,
            data: finalData,
            purpose: purpose,
            metadata: metadata
        )
    }

    public func inferMimeType(for url: URL) -> String {
        #if canImport(UniformTypeIdentifiers)
        if let utType = UTType(filenameExtension: url.pathExtension),
           let mime = utType.preferredMIMEType {
            return mime
        }
        #endif
        switch url.pathExtension.lowercased() {
        case "jpg", "jpeg": return "image/jpeg"
        case "png": return "image/png"
        case "webp": return "image/webp"
        case "pdf": return "application/pdf"
        case "txt": return "text/plain"
        case "json": return "application/json"
        default: return "application/octet-stream"
        }
    }

    #if canImport(ImageIO) && canImport(CoreGraphics)
    private static func downscaleImageIfNeeded(data: Data, maxDimension: Int, quality: Double) -> Data? {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
            return nil
        }
        let maxSide = max(image.width, image.height)
        guard maxSide > maxDimension else { return nil }

        let scale = Double(maxDimension) / Double(maxSide)
        let newWidth = max(1, Int(Double(image.width) * scale))
        let newHeight = max(1, Int(Double(image.height) * scale))
        guard let colorSpace = image.colorSpace ?? CGColorSpace(name: CGColorSpace.sRGB),
              let ctx = CGContext(
                  data: nil,
                  width: newWidth,
                  height: newHeight,
                  bitsPerComponent: 8,
                  bytesPerRow: 0,
                  space: colorSpace,
                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
              ) else {
            return nil
        }
        ctx.interpolationQuality = .high
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: newWidth, height: newHeight))
        guard let scaled = ctx.makeImage() else { return nil }

        let out = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(out, "public.jpeg" as CFString, 1, nil) else {
            return nil
        }
        let opts: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: quality]
        CGImageDestinationAddImage(dest, scaled, opts as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return nil }
        return out as Data
    }
    #endif
}
