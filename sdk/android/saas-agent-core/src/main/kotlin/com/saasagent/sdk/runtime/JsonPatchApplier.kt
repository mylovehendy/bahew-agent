package com.saasagent.sdk.runtime

import com.saasagent.sdk.protocol.JsonPatchOperation
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject

/**
 * Minimal RFC 6902 JSON Patch applier for AG-UI `STATE_DELTA` and `ACTIVITY_DELTA`.
 */
object JsonPatchApplier {
    fun apply(target: JsonElement, operations: List<JsonPatchOperation>): JsonElement {
        var current = target
        for (op in operations) {
            current = applySingle(current, op)
        }
        return current
    }

    private fun applySingle(root: JsonElement, op: JsonPatchOperation): JsonElement {
        val tokens = parsePointer(op.path)
        return when (op.op) {
            "add" -> setAt(root, tokens, op.value ?: JsonNull, replaceOnly = false)
            "replace" -> setAt(root, tokens, op.value ?: JsonNull, replaceOnly = true)
            "remove" -> removeAt(root, tokens)
            "copy" -> {
                val fromTokens = parsePointer(op.from ?: return root)
                val value = getAt(root, fromTokens) ?: return root
                setAt(root, tokens, value, replaceOnly = false)
            }
            "move" -> {
                val fromTokens = parsePointer(op.from ?: return root)
                val value = getAt(root, fromTokens) ?: return root
                val removed = removeAt(root, fromTokens)
                setAt(removed, tokens, value, replaceOnly = false)
            }
            "test" -> root
            else -> root
        }
    }

    private fun parsePointer(pointer: String): List<String> {
        if (pointer.isEmpty() || pointer == "/") {
            return if (pointer == "/") listOf("") else emptyList()
        }
        return pointer.removePrefix("/")
            .split("/")
            .map { it.replace("~1", "/").replace("~0", "~") }
    }

    private fun getAt(root: JsonElement, tokens: List<String>): JsonElement? {
        var curr: JsonElement = root
        for (t in tokens) {
            curr = when (curr) {
                is JsonObject -> curr[t] ?: return null
                is JsonArray -> {
                    val idx = t.toIntOrNull() ?: return null
                    curr.getOrNull(idx) ?: return null
                }
                else -> return null
            }
        }
        return curr
    }

    private fun setAt(
        node: JsonElement,
        tokens: List<String>,
        value: JsonElement,
        replaceOnly: Boolean,
    ): JsonElement {
        if (tokens.isEmpty()) return value
        val head = tokens.first()
        val tail = tokens.drop(1)

        return when (node) {
            is JsonObject -> {
                val mutable = node.toMutableMap()
                if (tail.isEmpty()) {
                    if (!replaceOnly || mutable.containsKey(head)) {
                        mutable[head] = value
                    }
                } else {
                    val child = mutable[head] ?: JsonObject(emptyMap())
                    mutable[head] = setAt(child, tail, value, replaceOnly)
                }
                JsonObject(mutable)
            }
            is JsonArray -> {
                val mutable = node.toMutableList()
                if (tail.isEmpty()) {
                    if (head == "-" && !replaceOnly) {
                        mutable.add(value)
                    } else {
                        val idx = head.toIntOrNull()
                        if (idx != null && idx in 0..mutable.size) {
                            if (idx < mutable.size) {
                                if (replaceOnly) mutable[idx] = value else mutable.add(idx, value)
                            } else if (!replaceOnly) {
                                mutable.add(value)
                            }
                        }
                    }
                } else {
                    val idx = head.toIntOrNull()
                    if (idx != null && idx in mutable.indices) {
                        mutable[idx] = setAt(mutable[idx], tail, value, replaceOnly)
                    }
                }
                JsonArray(mutable)
            }
            else -> node
        }
    }

    private fun removeAt(node: JsonElement, tokens: List<String>): JsonElement {
        if (tokens.isEmpty()) return JsonNull
        val head = tokens.first()
        val tail = tokens.drop(1)
        return when (node) {
            is JsonObject -> {
                val mutable = node.toMutableMap()
                if (tail.isEmpty()) {
                    mutable.remove(head)
                } else {
                    val child = mutable[head]
                    if (child != null) {
                        mutable[head] = removeAt(child, tail)
                    }
                }
                JsonObject(mutable)
            }
            is JsonArray -> {
                val mutable = node.toMutableList()
                val idx = head.toIntOrNull()
                if (idx != null && idx in mutable.indices) {
                    if (tail.isEmpty()) {
                        mutable.removeAt(idx)
                    } else {
                        mutable[idx] = removeAt(mutable[idx], tail)
                    }
                }
                JsonArray(mutable)
            }
            else -> node
        }
    }
}
