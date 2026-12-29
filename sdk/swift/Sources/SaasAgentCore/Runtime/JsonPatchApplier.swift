import Foundation

/// Minimal RFC 6902 JSON Patch applier for AG-UI `STATE_DELTA` and `ACTIVITY_DELTA`.
public enum JsonPatchApplier {
    public static func apply(target: JSONValue, operations: [JsonPatchOperation]) -> JSONValue {
        var current = target
        for op in operations {
            current = applySingle(root: current, op: op)
        }
        return current
    }

    private static func applySingle(root: JSONValue, op: JsonPatchOperation) -> JSONValue {
        let tokens = parsePointer(op.path)
        switch op.op {
        case "add":
            return setAt(node: root, tokens: tokens, value: op.value ?? .null, replaceOnly: false)
        case "replace":
            return setAt(node: root, tokens: tokens, value: op.value ?? .null, replaceOnly: true)
        case "remove":
            return removeAt(node: root, tokens: tokens)
        case "copy":
            guard let from = op.from,
                  let val = getAt(root: root, tokens: parsePointer(from)) else { return root }
            return setAt(node: root, tokens: tokens, value: val, replaceOnly: false)
        case "move":
            guard let from = op.from else { return root }
            let fromTokens = parsePointer(from)
            guard let val = getAt(root: root, tokens: fromTokens) else { return root }
            let removed = removeAt(node: root, tokens: fromTokens)
            return setAt(node: removed, tokens: tokens, value: val, replaceOnly: false)
        default:
            return root
        }
    }

    private static func parsePointer(_ pointer: String) -> [String] {
        if pointer.isEmpty { return [] }
        if pointer == "/" { return [""] }
        let trimmed = pointer.hasPrefix("/") ? String(pointer.dropFirst()) : pointer
        return trimmed
            .split(separator: "/", omittingEmptySubsequences: false)
            .map { String($0).replacingOccurrences(of: "~1", with: "/").replacingOccurrences(of: "~0", with: "~") }
    }

    private static func parseArrayIndex(_ token: String) -> Int? {
        guard !token.isEmpty, token.allSatisfy({ $0 >= "0" && $0 <= "9" }) else { return nil }
        return Int(token)
    }

    private static func getAt(root: JSONValue, tokens: [String]) -> JSONValue? {
        var current: JSONValue = root
        for token in tokens {
            switch current {
            case .object(let obj):
                guard let next = obj[token] else { return nil }
                current = next
            case .array(let arr):
                guard let idx = parseArrayIndex(token), arr.indices.contains(idx) else { return nil }
                current = arr[idx]
            default:
                return nil
            }
        }
        return current
    }

    private static func setAt(
        node: JSONValue,
        tokens: [String],
        value: JSONValue,
        replaceOnly: Bool
    ) -> JSONValue {
        guard let head = tokens.first else { return value }
        let tail = Array(tokens.dropFirst())

        switch node {
        case .object(var obj):
            if tail.isEmpty {
                if !replaceOnly || obj[head] != nil {
                    obj[head] = value
                }
            } else {
                let child = obj[head] ?? .object([:])
                obj[head] = setAt(node: child, tokens: tail, value: value, replaceOnly: replaceOnly)
            }
            return .object(obj)

        case .array(var arr):
            if tail.isEmpty {
                if head == "-" && !replaceOnly {
                    arr.append(value)
                } else if let idx = parseArrayIndex(head), idx >= 0 && idx <= arr.count {
                    if idx < arr.count {
                        if replaceOnly {
                            arr[idx] = value
                        } else {
                            arr.insert(value, at: idx)
                        }
                    } else if !replaceOnly {
                        arr.append(value)
                    }
                }
            } else if let idx = parseArrayIndex(head), arr.indices.contains(idx) {
                arr[idx] = setAt(node: arr[idx], tokens: tail, value: value, replaceOnly: replaceOnly)
            }
            return .array(arr)

        default:
            return node
        }
    }

    private static func removeAt(node: JSONValue, tokens: [String]) -> JSONValue {
        guard let head = tokens.first else { return .null }
        let tail = Array(tokens.dropFirst())

        switch node {
        case .object(var obj):
            if tail.isEmpty {
                obj.removeValue(forKey: head)
            } else if let child = obj[head] {
                obj[head] = removeAt(node: child, tokens: tail)
            }
            return .object(obj)

        case .array(var arr):
            if let idx = parseArrayIndex(head), arr.indices.contains(idx) {
                if tail.isEmpty {
                    arr.remove(at: idx)
                } else {
                    arr[idx] = removeAt(node: arr[idx], tokens: tail)
                }
            }
            return .array(arr)

        default:
            return node
        }
    }
}
