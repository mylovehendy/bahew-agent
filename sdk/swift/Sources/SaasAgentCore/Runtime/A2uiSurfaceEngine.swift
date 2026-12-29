import Foundation

public enum A2uiProtocolConstants {
    public static let protocolVersionV10 = "1.0"
    public static let protocolVersionV09 = "v0.9"
    public static let basicCatalogIdV10 = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
    public static let universalCatalogIdV10 = "https://saasagent.dev/a2ui/v1_0/universal_catalog.json"
    public static let basicCatalogIdV09 = "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"
    public static let universalCatalogIdV09 = "https://saasagent.dev/a2ui/v0_9/universal_catalog.json"

    public static func defaultV10ForwardedProps(
        supportedCatalogIds: [String] = [universalCatalogIdV10, basicCatalogIdV10]
    ) -> JSONObject {
        [
            "a2ui": .object([
                "capabilities": .object([
                    "1.0": .object([
                        "supportedCatalogIds": .array(supportedCatalogIds.map { .string($0) })
                    ])
                ])
            ])
        ]
    }
}

public struct A2uiSurfaceModel: Sendable, Equatable {
    public let surfaceId: String
    public let version: String
    public let catalogId: String?
    public let components: [String: JSONObject]
    public let dataModel: JSONObject
    public let rootId: String

    public init(
        surfaceId: String,
        version: String,
        catalogId: String? = nil,
        components: [String: JSONObject] = [:],
        dataModel: JSONObject = [:],
        rootId: String = "root"
    ) {
        self.surfaceId = surfaceId
        self.version = version
        self.catalogId = catalogId
        self.components = components
        self.dataModel = dataModel
        self.rootId = rootId
    }
}

public struct A2uiParsedTextResult: Sendable, Equatable {
    public let cleanText: String
    public let extractedSurfaces: [A2uiSurfaceModel]
}

public struct A2uiResolvedAction: Sendable, Equatable {
    public let name: String
    public let surfaceId: String
    public let context: JSONObject
}

/// Pure-Swift A2UI v1.0 / v0.9 state reducer, JSON Pointer binder, and defensive tag parser.
public enum A2uiSurfaceEngine {
    private struct MutableSurface {
        var surfaceId: String
        var version: String
        var catalogId: String?
        var components: [String: JSONObject]
        var dataModel: JSONObject
    }

    private static func normalizeVersion(_ raw: String?) -> String {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return A2uiProtocolConstants.protocolVersionV10
        }
        switch trimmed {
        case "v1.0", "v1", "1.0": return A2uiProtocolConstants.protocolVersionV10
        case "v0.9", "0.9": return A2uiProtocolConstants.protocolVersionV09
        default: return trimmed
        }
    }

    public static func fromActivities(_ activities: [ActivitySurfaceState]) -> [A2uiSurfaceModel] {
        var surfaces: [String: MutableSurface] = [:]
        var order: [String] = []

        func ensure(_ sid: String, version: String) {
            if surfaces[sid] == nil {
                surfaces[sid] = MutableSurface(surfaceId: sid, version: version, catalogId: nil, components: [:], dataModel: [:])
                order.append(sid)
            }
        }

        for act in activities where act.activityType == "a2ui-surface" {
            if let ops = act.content["a2ui_operations"]?.arrayValue?.compactMap({ $0.objectValue }) {
                applyOperations(to: &surfaces, order: &order, operations: ops)
            } else if act.content["surfaceId"] != nil,
                      let comps = act.content["components"]?.arrayValue?.compactMap({ $0.objectValue }) {
                let sid = act.content["surfaceId"]?.stringValue ?? "main"
                ensure(sid, version: A2uiProtocolConstants.protocolVersionV10)
                for comp in comps {
                    if let id = comp["id"]?.stringValue {
                        surfaces[sid]?.components[id] = comp
                    }
                }
                surfaces[sid]?.dataModel = act.content["dataModel"]?.objectValue ?? [:]
            }
        }

        return order.compactMap { sid in
            surfaces[sid].map {
                A2uiSurfaceModel(
                    surfaceId: $0.surfaceId,
                    version: $0.version,
                    catalogId: $0.catalogId,
                    components: $0.components,
                    dataModel: $0.dataModel
                )
            }
        }
    }

    public static func reduceOperations(_ operations: [JSONObject]) -> [A2uiSurfaceModel] {
        var surfaces: [String: MutableSurface] = [:]
        var order: [String] = []
        applyOperations(to: &surfaces, order: &order, operations: operations)
        return order.compactMap { sid in
            surfaces[sid].map {
                A2uiSurfaceModel(
                    surfaceId: $0.surfaceId,
                    version: $0.version,
                    catalogId: $0.catalogId,
                    components: $0.components,
                    dataModel: $0.dataModel
                )
            }
        }
    }

    private static func applyOperations(
        to surfaces: inout [String: MutableSurface],
        order: inout [String],
        operations: [JSONObject]
    ) {
        func ensure(_ sid: String, version: String) {
            if surfaces[sid] == nil {
                surfaces[sid] = MutableSurface(surfaceId: sid, version: version, catalogId: nil, components: [:], dataModel: [:])
                order.append(sid)
            }
        }

        for op in operations {
            let normVer = normalizeVersion(op["version"]?.stringValue)

            if let cs = op["createSurface"]?.objectValue {
                let rawSid = cs["surfaceId"]?.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines)
                let sid = (rawSid?.isEmpty == false) ? rawSid! : "main"
                var comps: [String: JSONObject] = [:]
                for item in cs["components"]?.arrayValue?.compactMap({ $0.objectValue }) ?? [] {
                    if let id = item["id"]?.stringValue {
                        comps[id] = item
                    }
                }
                if surfaces[sid] == nil { order.append(sid) }
                surfaces[sid] = MutableSurface(
                    surfaceId: sid,
                    version: normVer,
                    catalogId: cs["catalogId"]?.stringValue,
                    components: comps,
                    dataModel: cs["dataModel"]?.objectValue ?? [:]
                )
                continue
            }

            if let uc = op["updateComponents"]?.objectValue {
                let rawSid = uc["surfaceId"]?.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines)
                let sid = (rawSid?.isEmpty == false) ? rawSid! : "main"
                ensure(sid, version: normVer)
                for item in uc["components"]?.arrayValue?.compactMap({ $0.objectValue }) ?? [] {
                    if let id = item["id"]?.stringValue {
                        surfaces[sid]?.components[id] = item
                    }
                }
                continue
            }

            if let udm = op["updateDataModel"]?.objectValue {
                let rawSid = udm["surfaceId"]?.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines)
                let sid = (rawSid?.isEmpty == false) ? rawSid! : "main"
                ensure(sid, version: normVer)
                let path = udm["path"]?.stringValue ?? "/"
                let value = udm["value"]
                if path == "/" || path.isEmpty {
                    if let obj = value?.objectValue {
                        surfaces[sid]?.dataModel = obj
                    } else if value == nil || value == .null {
                        surfaces[sid]?.dataModel = [:]
                    }
                } else {
                    let effective = (value == .null) ? nil : value
                    if let current = surfaces[sid]?.dataModel {
                        surfaces[sid]?.dataModel = setPointer(root: current, pointer: path, value: effective)
                    }
                }
                continue
            }

            if let ds = op["deleteSurface"]?.objectValue,
               let sid = ds["surfaceId"]?.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines),
               !sid.isEmpty {
                surfaces.removeValue(forKey: sid)
                order.removeAll { $0 == sid }
            }
        }
    }

    public static func extractAndStripFromText(_ rawText: String) -> A2uiParsedTextResult {
        if rawText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return A2uiParsedTextResult(cleanText: rawText, extractedSurfaces: [])
        }
        guard
            let completeBlockRegex = try? NSRegularExpression(
                pattern: #"<a2ui(?:-(?:json|express))?>\s*([\s\S]*?)\s*</a2ui(?:-(?:json|express))?>"#,
                options: [.caseInsensitive]
            ),
            let jsonBlockRegex = try? NSRegularExpression(
                pattern: #"<a2ui-json>\s*([\s\S]*?)\s*</a2ui-json>"#,
                options: [.caseInsensitive]
            ),
            let unclosedTailRegex = try? NSRegularExpression(
                pattern: #"<a2ui(?:-(?:json|express))?>[\s\S]*$"#,
                options: [.caseInsensitive]
            ),
            let multiNewlineRegex = try? NSRegularExpression(pattern: #"\n{3,}"#)
        else {
            return A2uiParsedTextResult(cleanText: rawText, extractedSurfaces: [])
        }
        var ops: [JSONObject] = []
        let fullRange = NSRange(rawText.startIndex..<rawText.endIndex, in: rawText)
        let matches = jsonBlockRegex.matches(in: rawText, range: fullRange)
        for match in matches {
            guard match.numberOfRanges > 1,
                  let range = Range(match.range(at: 1), in: rawText) else { continue }
            let payload = String(rawText[range]).trimmingCharacters(in: .whitespacesAndNewlines)
            guard !payload.isEmpty, let parsed = try? JSONValue.from(jsonString: payload) else { continue }
            if let arr = parsed.arrayValue {
                ops.append(contentsOf: arr.compactMap { $0.objectValue })
            } else if let obj = parsed.objectValue {
                ops.append(obj)
            }
        }

        var stripped = completeBlockRegex.stringByReplacingMatches(in: rawText, range: fullRange, withTemplate: "")
        let r2 = NSRange(stripped.startIndex..<stripped.endIndex, in: stripped)
        stripped = unclosedTailRegex.stringByReplacingMatches(in: stripped, range: r2, withTemplate: "")
        let r3 = NSRange(stripped.startIndex..<stripped.endIndex, in: stripped)
        stripped = multiNewlineRegex.stringByReplacingMatches(in: stripped, range: r3, withTemplate: "\n\n")
            .trimmingCharacters(in: .whitespacesAndNewlines)

        let extracted = ops.isEmpty ? [] : reduceOperations(ops)
        return A2uiParsedTextResult(cleanText: stripped, extractedSurfaces: extracted)
    }

    public static func resolvePointer(root: JSONValue?, pointer: String?) -> JSONValue? {
        guard let pointer, !pointer.isEmpty, pointer != "/" else { return root }
        let trimmed = pointer.hasPrefix("/") ? String(pointer.dropFirst()) : pointer
        var curr = root
        for rawSeg in trimmed.split(separator: "/", omittingEmptySubsequences: false) {
            let seg = String(rawSeg).replacingOccurrences(of: "~1", with: "/").replacingOccurrences(of: "~0", with: "~")
            switch curr {
            case .object(let obj):
                curr = obj[seg]
            case .array(let arr):
                guard seg.allSatisfy({ $0 >= "0" && $0 <= "9" }),
                      let idx = Int(seg),
                      arr.indices.contains(idx) else { return nil }
                curr = arr[idx]
            default:
                return nil
            }
            if curr == nil { return nil }
        }
        return curr
    }

    public static func setPointer(root: JSONObject, pointer: String, value: JSONValue?) -> JSONObject {
        if pointer.isEmpty || pointer == "/" {
            return value?.objectValue ?? root
        }
        let trimmed = pointer.hasPrefix("/") ? String(pointer.dropFirst()) : pointer
        let segments = trimmed
            .split(separator: "/", omittingEmptySubsequences: false)
            .map { String($0).replacingOccurrences(of: "~1", with: "/").replacingOccurrences(of: "~0", with: "~") }
        return setPointerRecursive(current: .object(root), segments: segments, index: 0, value: value)
    }

    private static func setPointerRecursive(
        current: JSONValue?,
        segments: [String],
        index: Int,
        value: JSONValue?
    ) -> JSONObject {
        let key = segments[index]
        var copy = current?.objectValue ?? [:]
        if index == segments.count - 1 {
            if let value {
                copy[key] = value
            } else {
                copy.removeValue(forKey: key)
            }
        } else {
            copy[key] = .object(
                setPointerRecursive(current: copy[key], segments: segments, index: index + 1, value: value)
            )
        }
        return copy
    }

    public static func bindingPath(_ raw: JSONValue?) -> String? {
        guard let obj = raw?.objectValue else { return nil }
        return obj["@path"]?.stringValue ?? obj["path"]?.stringValue
    }

    public static func evalValue(_ raw: JSONValue?, dataModel: JSONObject, scopeItem: JSONValue? = nil) -> JSONValue? {
        guard let raw, raw != .null else { return nil }
        if let obj = raw.objectValue {
            if let ptr = bindingPath(raw) {
                if ptr.hasPrefix("/") {
                    return resolvePointer(root: .object(dataModel), pointer: ptr)
                }
                if let scopeItem {
                    return resolvePointer(root: scopeItem, pointer: "/\(ptr)")
                }
                return nil
            }
            if obj["@call"] != nil || obj["call"] != nil {
                return nil
            }
        }
        return raw
    }

    public static func evalString(_ raw: JSONValue?, dataModel: JSONObject, scopeItem: JSONValue? = nil) -> String? {
        guard let resolved = evalValue(raw, dataModel: dataModel, scopeItem: scopeItem), resolved != .null else {
            return nil
        }
        switch resolved {
        case .string(let s): return s
        case .bool(let b): return b ? "true" : "false"
        case .number(let n):
            if n.rounded(.towardZero) == n { return String(Int64(n)) }
            return String(n)
        default:
            return resolved.toJSONString()
        }
    }

    public static func evalNumber(_ raw: JSONValue?, dataModel: JSONObject, scopeItem: JSONValue? = nil) -> Double? {
        guard let resolved = evalValue(raw, dataModel: dataModel, scopeItem: scopeItem) else { return nil }
        if let n = resolved.doubleValue, n.isFinite { return n }
        if let s = resolved.stringValue, let n = Double(s), n.isFinite { return n }
        return nil
    }

    public static func evalBool(_ raw: JSONValue?, dataModel: JSONObject, scopeItem: JSONValue? = nil) -> Bool? {
        guard let resolved = evalValue(raw, dataModel: dataModel, scopeItem: scopeItem) else { return nil }
        if let b = resolved.boolValue { return b }
        if let s = resolved.stringValue {
            if s == "true" { return true }
            if s == "false" { return false }
        }
        return nil
    }

    public static func resolveChildren(
        _ childrenEl: JSONValue?,
        dataModel: JSONObject,
        scopeItem: JSONValue? = nil
    ) -> [(componentId: String, scopeItem: JSONValue?)] {
        if let arr = childrenEl?.arrayValue {
            return arr.compactMap { $0.stringValue }.map { ($0, scopeItem) }
        }
        if let obj = childrenEl?.objectValue,
           let compId = obj["componentId"]?.stringValue,
           let path = obj["@path"]?.stringValue ?? obj["path"]?.stringValue,
           let items = evalValue(.object(["@path": .string(path)]), dataModel: dataModel, scopeItem: scopeItem)?.arrayValue {
            return items.map { (compId, $0) }
        }
        return []
    }

    public static func resolveAction(
        surfaceId: String,
        actionEl: JSONValue?,
        dataModel: JSONObject,
        scopeItem: JSONValue? = nil
    ) -> A2uiResolvedAction? {
        guard let obj = actionEl?.objectValue else { return nil }
        let evtObj = obj["event"]?.objectValue ?? obj
        let rawName = evtObj["name"]?.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines)
        let name = (rawName?.isEmpty == false) ? rawName! : "user_action"
        var context: JSONObject = [:]
        if let rawCtx = evtObj["context"]?.objectValue {
            for (k, v) in rawCtx {
                context[k] = evalValue(v, dataModel: dataModel, scopeItem: scopeItem) ?? .null
            }
        }
        return A2uiResolvedAction(name: name, surfaceId: surfaceId, context: context)
    }
}
