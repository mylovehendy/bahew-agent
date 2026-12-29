import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

public struct HTTPResponse: Sendable {
    public let statusCode: Int
    public let headers: [String: String]
    public let body: Data

    public init(statusCode: Int, headers: [String: String] = [:], body: Data = Data()) {
        self.statusCode = statusCode
        self.headers = headers
        self.body = body
    }

    public var isOK: Bool { (200...299).contains(statusCode) }
}

public struct HTTPStreamResponse: Sendable {
    public let statusCode: Int
    public let headers: [String: String]
    public let bodyChunks: AsyncThrowingStream<Data, Error>

    public init(
        statusCode: Int,
        headers: [String: String] = [:],
        bodyChunks: AsyncThrowingStream<Data, Error>
    ) {
        self.statusCode = statusCode
        self.headers = headers
        self.bodyChunks = bodyChunks
    }

    public var isOK: Bool { (200...299).contains(statusCode) }
}

public protocol HTTPTransport: Sendable {
    func send(_ request: URLRequest) async throws -> HTTPResponse
    func stream(_ request: URLRequest) async throws -> HTTPStreamResponse
}

public final class URLSessionHTTPTransport: HTTPTransport, @unchecked Sendable {
    private let session: URLSession

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public func send(_ request: URLRequest) async throws -> HTTPResponse {
        try await withCheckedThrowingContinuation { continuation in
            let task = session.dataTask(with: request) { data, response, error in
                if let error {
                    continuation.resume(throwing: SaasAgentError.network(error.localizedDescription))
                    return
                }
                guard let http = response as? HTTPURLResponse else {
                    continuation.resume(throwing: SaasAgentError.network("Non-HTTP response received"))
                    return
                }
                var hdrs: [String: String] = [:]
                for (k, v) in http.allHeaderFields {
                    hdrs[String(describing: k)] = String(describing: v)
                }
                continuation.resume(
                    returning: HTTPResponse(statusCode: http.statusCode, headers: hdrs, body: data ?? Data())
                )
            }
            task.resume()
        }
    }

    public func stream(_ request: URLRequest) async throws -> HTTPStreamResponse {
        #if canImport(Darwin)
        if #available(iOS 15.0, macOS 12.0, *) {
            do {
                let (bytes, response) = try await session.bytes(for: request)
                guard let http = response as? HTTPURLResponse else {
                    throw SaasAgentError.network("Non-HTTP streaming response received")
                }
                var hdrs: [String: String] = [:]
                for (k, v) in http.allHeaderFields {
                    hdrs[String(describing: k)] = String(describing: v)
                }
                let stream = AsyncThrowingStream<Data, Error> { continuation in
                    let t = Task {
                        do {
                            var buffer = Data()
                            for try await byte in bytes {
                                buffer.append(byte)
                                if byte == 0x0A || buffer.count >= 4096 {
                                    continuation.yield(buffer)
                                    buffer.removeAll(keepingCapacity: true)
                                }
                            }
                            if !buffer.isEmpty {
                                continuation.yield(buffer)
                            }
                            continuation.finish()
                        } catch {
                            continuation.finish(throwing: SaasAgentError.network(error.localizedDescription))
                        }
                    }
                    continuation.onTermination = { _ in t.cancel() }
                }
                return HTTPStreamResponse(statusCode: http.statusCode, headers: hdrs, bodyChunks: stream)
            } catch let err as SaasAgentError {
                throw err
            } catch {
                throw SaasAgentError.network(error.localizedDescription)
            }
        }
        #endif
        let resp = try await send(request)
        let chunks = AsyncThrowingStream<Data, Error> { continuation in
            if !resp.body.isEmpty {
                continuation.yield(resp.body)
            }
            continuation.finish()
        }
        return HTTPStreamResponse(statusCode: resp.statusCode, headers: resp.headers, bodyChunks: chunks)
    }
}

/// Async HTTP + AG-UI SSE transport with single-flight 401 refresh rotation.
public final class SaasAgentHTTPClient: Sendable {
    public let baseUrl: String
    public let authCoordinator: AuthCoordinator
    public let authOptions: RuntimeAuthOptions
    private let platformAdminKey: String?
    private let transport: HTTPTransport

    public init(
        baseUrl: String,
        authCoordinator: AuthCoordinator,
        authOptions: RuntimeAuthOptions = RuntimeAuthOptions(),
        platformAdminKey: String? = nil,
        transport: HTTPTransport = URLSessionHTTPTransport()
    ) {
        self.baseUrl = baseUrl.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        self.authCoordinator = authCoordinator
        self.authOptions = authOptions
        self.platformAdminKey = platformAdminKey
        self.transport = transport
    }

    public func buildURL(path: String, query: [String: String?] = [:]) throws -> URL {
        let normalizedPath = path.hasPrefix("/") ? path : "/\(path)"
        guard var components = URLComponents(string: "\(baseUrl)\(normalizedPath)") else {
            throw SaasAgentError.protocolError("Invalid URL: \(baseUrl)\(normalizedPath)")
        }
        let items = query.compactMap { k, v -> URLQueryItem? in
            guard let v else { return nil }
            return URLQueryItem(name: k, value: v)
        }
        if !items.isEmpty {
            components.queryItems = items.sorted { $0.name < $1.name }
        }
        guard let url = components.url else {
            throw SaasAgentError.protocolError("Failed to construct URL for \(path)")
        }
        return url
    }

    private func makeRequest(
        method: String,
        url: URL,
        accessToken: String?,
        headers: [String: String] = [:],
        body: Data? = nil
    ) -> URLRequest {
        var req = URLRequest(url: url)
        req.httpMethod = method
        if let accessToken, !accessToken.isEmpty {
            req.setValue("Bearer \(accessToken)", forHTTPHeaderField: "Authorization")
        }
        if let appId = authOptions.appId, !appId.isEmpty {
            req.setValue(appId, forHTTPHeaderField: "X-App-Id")
        }
        if let appSlug = authOptions.appSlug, !appSlug.isEmpty {
            req.setValue(appSlug, forHTTPHeaderField: "X-App-Slug")
        }
        if let adminKey = platformAdminKey, !adminKey.isEmpty {
            req.setValue(adminKey, forHTTPHeaderField: "X-Platform-Admin-Key")
        }
        for (k, v) in headers {
            req.setValue(v, forHTTPHeaderField: k)
        }
        req.httpBody = body
        return req
    }

    public static func parseAPIError(statusCode: Int, rawData: Data) -> SaasAgentError {
        let rawText = String(data: rawData, encoding: .utf8) ?? ""
        var code = "HTTP_ERROR"
        var message = rawText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "HTTP \(statusCode)" : rawText
        if let obj = (try? JSONValue.from(jsonString: rawText))?.objectValue {
            if let errObj = obj["error"]?.objectValue {
                if let c = errObj["code"]?.stringValue, !c.isEmpty { code = c }
                if let m = errObj["message"]?.stringValue, !m.isEmpty { message = m }
            } else if let detail = obj["detail"]?.stringValue, !detail.trimmingCharacters(in: .whitespaces).isEmpty {
                message = detail
            }
        }
        return SaasAgentError.apiError(statusCode: statusCode, code: code, message: message)
    }

    private func executeWithAuthRetry(
        method: String,
        path: String,
        query: [String: String?] = [:],
        headers: [String: String] = [:],
        body: Data? = nil
    ) async throws -> HTTPResponse {
        let url = try buildURL(path: path, query: query)
        let tokenBefore = try await authCoordinator.currentAccessToken()
        let firstReq = makeRequest(method: method, url: url, accessToken: tokenBefore, headers: headers, body: body)
        let firstResp = try await transport.send(firstReq)

        if firstResp.statusCode != 401 {
            if !firstResp.isOK {
                throw Self.parseAPIError(statusCode: firstResp.statusCode, rawData: firstResp.body)
            }
            return firstResp
        }

        let refreshed: String?
        do {
            refreshed = try await authCoordinator.refreshAfterUnauthorized(failedAccessToken: tokenBefore)
        } catch {
            refreshed = nil
        }

        guard let newToken = refreshed else {
            throw Self.parseAPIError(statusCode: 401, rawData: firstResp.body)
        }

        let retryReq = makeRequest(method: method, url: url, accessToken: newToken, headers: headers, body: body)
        let retryResp = try await transport.send(retryReq)
        if !retryResp.isOK {
            throw Self.parseAPIError(statusCode: retryResp.statusCode, rawData: retryResp.body)
        }
        return retryResp
    }

    public func getJSON<T: Decodable>(
        _ path: String,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws -> T {
        let resp = try await executeWithAuthRetry(method: "GET", path: path, query: query, headers: headers)
        return try decodeJSON(resp.body)
    }

    public func postJSON<B: Encodable, T: Decodable>(
        _ path: String,
        body: B,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws -> T {
        var hdrs = headers
        hdrs["Content-Type"] = "application/json"
        let data = try JSONEncoder().encode(body)
        let resp = try await executeWithAuthRetry(method: "POST", path: path, query: query, headers: hdrs, body: data)
        return try decodeJSON(resp.body)
    }

    public func postEmptyJSON<T: Decodable>(
        _ path: String,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws -> T {
        var hdrs = headers
        hdrs["Content-Type"] = "application/json"
        let resp = try await executeWithAuthRetry(method: "POST", path: path, query: query, headers: hdrs, body: Data("{}".utf8))
        return try decodeJSON(resp.body)
    }

    public func postNoContent<B: Encodable>(
        _ path: String,
        body: B,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws {
        var hdrs = headers
        hdrs["Content-Type"] = "application/json"
        let data = try JSONEncoder().encode(body)
        _ = try await executeWithAuthRetry(method: "POST", path: path, query: query, headers: hdrs, body: data)
    }

    public func patchJSON<B: Encodable, T: Decodable>(
        _ path: String,
        body: B,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws -> T {
        var hdrs = headers
        hdrs["Content-Type"] = "application/json"
        let data = try JSONEncoder().encode(body)
        let resp = try await executeWithAuthRetry(method: "PATCH", path: path, query: query, headers: hdrs, body: data)
        return try decodeJSON(resp.body)
    }

    public func putJSON<B: Encodable, T: Decodable>(
        _ path: String,
        body: B,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws -> T {
        var hdrs = headers
        hdrs["Content-Type"] = "application/json"
        let data = try JSONEncoder().encode(body)
        let resp = try await executeWithAuthRetry(method: "PUT", path: path, query: query, headers: hdrs, body: data)
        return try decodeJSON(resp.body)
    }

    public func delete(
        _ path: String,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws {
        _ = try await executeWithAuthRetry(method: "DELETE", path: path, query: query, headers: headers)
    }

    public func downloadBytes(
        _ path: String,
        query: [String: String?] = [:],
        headers: [String: String] = [:]
    ) async throws -> Data {
        let resp = try await executeWithAuthRetry(method: "GET", path: path, query: query, headers: headers)
        return resp.body
    }

    public func postMultipartFile<T: Decodable>(
        _ path: String,
        filename: String,
        contentType: String,
        data: Data,
        purpose: String = "attachment",
        metadataJson: String? = nil
    ) async throws -> T {
        let boundary = "----SaasAgentBoundary\(UUID().uuidString.replacingOccurrences(of: "-", with: ""))"
        var body = Data()

        func append(_ string: String) {
            body.append(Data(string.utf8))
        }

        append("--\(boundary)\r\n")
        append("Content-Disposition: form-data; name=\"purpose\"\r\n\r\n")
        append("\(purpose)\r\n")

        if let metadataJson, !metadataJson.trimmingCharacters(in: .whitespaces).isEmpty {
            append("--\(boundary)\r\n")
            append("Content-Disposition: form-data; name=\"metadata_json\"\r\n\r\n")
            append("\(metadataJson)\r\n")
        }

        append("--\(boundary)\r\n")
        append("Content-Disposition: form-data; name=\"file\"; filename=\"\(filename)\"\r\n")
        append("Content-Type: \(contentType)\r\n\r\n")
        body.append(data)
        append("\r\n--\(boundary)--\r\n")

        let resp = try await executeWithAuthRetry(
            method: "POST",
            path: path,
            headers: ["Content-Type": "multipart/form-data; boundary=\(boundary)"],
            body: body
        )
        return try decodeJSON(resp.body)
    }

    public func postUnauthenticatedJSON<B: Encodable, T: Decodable>(
        _ path: String,
        body: B
    ) async throws -> T {
        let url = try buildURL(path: path)
        var hdrs: [String: String] = ["Content-Type": "application/json"]
        if let appId = authOptions.appId, !appId.isEmpty { hdrs["X-App-Id"] = appId }
        if let appSlug = authOptions.appSlug, !appSlug.isEmpty { hdrs["X-App-Slug"] = appSlug }
        let req = makeRequest(method: "POST", url: url, accessToken: nil, headers: hdrs, body: try JSONEncoder().encode(body))
        let resp = try await transport.send(req)
        if !resp.isOK {
            throw Self.parseAPIError(statusCode: resp.statusCode, rawData: resp.body)
        }
        return try decodeJSON(resp.body)
    }

    private func decodeJSON<T: Decodable>(_ data: Data) throws -> T {
        do {
            return try JSONDecoder().decode(T.self, from: data)
        } catch {
            throw SaasAgentError.protocolError("Failed to decode JSON response: \(error.localizedDescription)")
        }
    }

    public func streamSSE(
        _ path: String,
        method: String = "GET",
        query: [String: String?] = [:],
        headers: [String: String] = [:],
        body: Data? = nil
    ) -> AsyncThrowingStream<AguiSseFrame, Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let url = try buildURL(path: path, query: query)
                    var hdrs = headers
                    hdrs["Accept"] = "text/event-stream"

                    var tokenBefore = try await authCoordinator.currentAccessToken()
                    var streamResp = try await transport.stream(
                        makeRequest(method: method, url: url, accessToken: tokenBefore, headers: hdrs, body: body)
                    )

                    if streamResp.statusCode == 401 {
                        var errData = Data()
                        for try await chunk in streamResp.bodyChunks { errData.append(chunk) }
                        let refreshed = try? await authCoordinator.refreshAfterUnauthorized(failedAccessToken: tokenBefore)
                        guard let newToken = refreshed else {
                            throw Self.parseAPIError(statusCode: 401, rawData: errData)
                        }
                        tokenBefore = newToken
                        streamResp = try await transport.stream(
                            makeRequest(method: method, url: url, accessToken: newToken, headers: hdrs, body: body)
                        )
                    }

                    if !streamResp.isOK {
                        var errData = Data()
                        for try await chunk in streamResp.bodyChunks { errData.append(chunk) }
                        throw Self.parseAPIError(statusCode: streamResp.statusCode, rawData: errData)
                    }

                    var lineBuffer = ""
                    var currentId: Int?
                    var dataLines: [String] = []

                    func flushFrame() throws -> AguiSseFrame? {
                        guard !dataLines.isEmpty else {
                            currentId = nil
                            return nil
                        }
                        let payload = dataLines.joined(separator: "\n")
                        let seq = currentId
                        currentId = nil
                        dataLines.removeAll(keepingCapacity: true)
                        guard let obj = (try JSONValue.from(jsonString: payload)).objectValue else {
                            throw SaasAgentError.protocolError("Invalid AG-UI SSE JSON object")
                        }
                        let ev = AguiEventParser.parse(object: obj)
                        return AguiSseFrame(seq: seq, event: ev, data: obj, rawJson: payload)
                    }

                    func processLine(_ rawLine: String) throws {
                        let line = rawLine.hasSuffix("\r") ? String(rawLine.dropLast()) : rawLine
                        if line.isEmpty {
                            if let frame = try flushFrame() {
                                continuation.yield(frame)
                            }
                            return
                        }
                        if line.hasPrefix(":") { return }
                        if line.hasPrefix("id:") {
                            let idStr = line.dropFirst(3).trimmingCharacters(in: .whitespaces)
                            if let parsed = Int(idStr) { currentId = parsed }
                        } else if line.hasPrefix("data:") {
                            var rest = line.dropFirst(5)
                            while rest.first == " " { rest = rest.dropFirst() }
                            dataLines.append(String(rest))
                        }
                    }

                    for try await chunk in streamResp.bodyChunks {
                        guard let text = String(data: chunk, encoding: .utf8) else { continue }
                        lineBuffer.append(text)
                        while let newlineIdx = lineBuffer.firstIndex(of: "\n") {
                            let line = String(lineBuffer[..<newlineIdx])
                            lineBuffer.removeSubrange(...newlineIdx)
                            try processLine(line)
                        }
                    }
                    if !lineBuffer.isEmpty {
                        try processLine(lineBuffer)
                    }
                    if let last = try flushFrame() {
                        continuation.yield(last)
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }
}
