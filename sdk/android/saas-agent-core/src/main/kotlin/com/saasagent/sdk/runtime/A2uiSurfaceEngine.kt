package com.saasagent.sdk.runtime

import com.saasagent.sdk.protocol.SaasAgentJson
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive

object A2uiProtocolConstants {
    const val PROTOCOL_VERSION_V10 = "1.0"
    const val PROTOCOL_VERSION_V09 = "v0.9"
    const val BASIC_CATALOG_ID_V10 = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
    const val UNIVERSAL_CATALOG_ID_V10 = "https://saasagent.dev/a2ui/v1_0/universal_catalog.json"
    const val BASIC_CATALOG_ID_V09 = "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"
    const val UNIVERSAL_CATALOG_ID_V09 = "https://saasagent.dev/a2ui/v0_9/universal_catalog.json"

    /**
     * Builds AG-UI `forwardedProps.a2ui` capabilities advertising A2UI 1.0 support.
     */
    fun defaultV10ForwardedProps(
        supportedCatalogIds: List<String> = listOf(UNIVERSAL_CATALOG_ID_V10, BASIC_CATALOG_ID_V10),
    ): JsonObject = buildJsonObject {
        put(
            "a2ui",
            buildJsonObject {
                put(
                    "capabilities",
                    buildJsonObject {
                        put(
                            PROTOCOL_VERSION_V10,
                            buildJsonObject {
                                put(
                                    "supportedCatalogIds",
                                    JsonArray(supportedCatalogIds.map { JsonPrimitive(it) }),
                                )
                            },
                        )
                    },
                )
            },
        )
    }
}

data class A2uiSurfaceModel(
    val surfaceId: String,
    val version: String = A2uiProtocolConstants.PROTOCOL_VERSION_V10,
    val catalogId: String? = null,
    val components: Map<String, JsonObject> = emptyMap(),
    val dataModel: JsonObject = JsonObject(emptyMap()),
    val rootId: String = "root",
)

data class A2uiParsedTextResult(
    val cleanText: String,
    val extractedSurfaces: List<A2uiSurfaceModel>,
)

data class A2uiResolvedAction(
    val name: String,
    val surfaceId: String,
    val context: JsonObject,
)

/**
 * Pure-Kotlin A2UI v1.0 / v0.9 state reducer, JSON Pointer binder, and defensive inline-tag parser.
 */
object A2uiSurfaceEngine {
    private val completeBlockRegex = Regex(
        """<a2ui(?:-(?:json|express))?>\s*([\s\S]*?)\s*</a2ui(?:-(?:json|express))?>""",
        setOf(RegexOption.IGNORE_CASE),
    )
    private val jsonBlockRegex = Regex(
        """<a2ui-json>\s*([\s\S]*?)\s*</a2ui-json>""",
        setOf(RegexOption.IGNORE_CASE),
    )
    private val unclosedTailRegex = Regex(
        """<a2ui(?:-(?:json|express))?>[\s\S]*$""",
        setOf(RegexOption.IGNORE_CASE),
    )

    fun fromActivities(activities: List<ActivitySurfaceState>): List<A2uiSurfaceModel> {
        val surfaces = linkedMapOf<String, MutableSurface>()
        for (act in activities) {
            if (act.activityType != "a2ui-surface") continue
            val opsEl = act.content["a2ui_operations"] as? JsonArray
            if (opsEl != null) {
                val ops = opsEl.mapNotNull { it as? JsonObject }
                applyOperations(surfaces, ops)
            } else if (act.content["surfaceId"] != null && act.content["components"] is JsonArray) {
                val sid = act.content["surfaceId"]?.jsonPrimitive?.contentOrNull ?: "main"
                val comps = (act.content["components"] as? JsonArray)?.mapNotNull { it as? JsonObject }.orEmpty()
                val dm = act.content["dataModel"] as? JsonObject ?: JsonObject(emptyMap())
                val st = surfaces.getOrPut(sid) { MutableSurface(sid) }
                comps.forEach { comp ->
                    val id = comp["id"]?.jsonPrimitive?.contentOrNull ?: return@forEach
                    st.components[id] = comp
                }
                st.dataModel = dm
            }
        }
        return surfaces.values.map { it.toImmutable() }
    }

    fun reduceOperations(operations: List<JsonObject>): List<A2uiSurfaceModel> {
        val surfaces = linkedMapOf<String, MutableSurface>()
        applyOperations(surfaces, operations)
        return surfaces.values.map { it.toImmutable() }
    }

    /**
     * Strips `<a2ui-json>` / `<a2ui-express>` / `<a2ui>` blocks (including unclosed streaming tails)
     * and parses any complete `<a2ui-json>` blocks into [A2uiSurfaceModel]s as a defensive fallback.
     */
    fun extractAndStripFromText(rawText: String): A2uiParsedTextResult {
        if (rawText.isBlank()) {
            return A2uiParsedTextResult(cleanText = rawText, extractedSurfaces = emptyList())
        }
        val ops = mutableListOf<JsonObject>()
        for (match in jsonBlockRegex.findAll(rawText)) {
            val payload = match.groupValues.getOrNull(1)?.trim().orEmpty()
            if (payload.isEmpty()) continue
            runCatching { SaasAgentJson.parseToJsonElement(payload) }
                .getOrNull()
                ?.let { el ->
                    when (el) {
                        is JsonArray -> el.mapNotNullTo(ops) { it as? JsonObject }
                        is JsonObject -> ops.add(el)
                        else -> Unit
                    }
                }
        }
        var stripped = completeBlockRegex.replace(rawText, "")
        stripped = unclosedTailRegex.replace(stripped, "")
        stripped = stripped.replace(Regex("""\n{3,}"""), "\n\n").trim()
        val extracted = if (ops.isNotEmpty()) reduceOperations(ops) else emptyList()
        return A2uiParsedTextResult(cleanText = stripped, extractedSurfaces = extracted)
    }

    private fun applyOperations(
        surfaces: LinkedHashMap<String, MutableSurface>,
        operations: List<JsonObject>,
    ) {
        for (op in operations) {
            val rawVer = op["version"]?.jsonPrimitive?.contentOrNull?.trim()
            val normVer = when (rawVer) {
                "v1.0", "v1", "1.0" -> A2uiProtocolConstants.PROTOCOL_VERSION_V10
                "v0.9", "0.9" -> A2uiProtocolConstants.PROTOCOL_VERSION_V09
                null, "" -> A2uiProtocolConstants.PROTOCOL_VERSION_V10
                else -> rawVer
            }

            val cs = op["createSurface"] as? JsonObject
            if (cs != null) {
                val sid = cs["surfaceId"]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotBlank() } ?: "main"
                val st = MutableSurface(
                    surfaceId = sid,
                    version = normVer,
                    catalogId = cs["catalogId"]?.jsonPrimitive?.contentOrNull,
                )
                (cs["components"] as? JsonArray)?.forEach { item ->
                    val comp = item as? JsonObject ?: return@forEach
                    val id = comp["id"]?.jsonPrimitive?.contentOrNull ?: return@forEach
                    st.components[id] = comp
                }
                val dm = cs["dataModel"] as? JsonObject
                if (dm != null) {
                    st.dataModel = dm
                }
                surfaces[sid] = st
                continue
            }

            val uc = op["updateComponents"] as? JsonObject
            if (uc != null) {
                val sid = uc["surfaceId"]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotBlank() } ?: "main"
                val st = surfaces.getOrPut(sid) { MutableSurface(sid, version = normVer) }
                (uc["components"] as? JsonArray)?.forEach { item ->
                    val comp = item as? JsonObject ?: return@forEach
                    val id = comp["id"]?.jsonPrimitive?.contentOrNull ?: return@forEach
                    st.components[id] = comp
                }
                continue
            }

            val udm = op["updateDataModel"] as? JsonObject
            if (udm != null) {
                val sid = udm["surfaceId"]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotBlank() } ?: "main"
                val st = surfaces.getOrPut(sid) { MutableSurface(sid, version = normVer) }
                val path = udm["path"]?.jsonPrimitive?.contentOrNull ?: "/"
                val value = udm["value"]
                if (path == "/" || path.isEmpty()) {
                    if (value is JsonObject) {
                        st.dataModel = value
                    } else if (value == null || value is JsonNull) {
                        st.dataModel = JsonObject(emptyMap())
                    }
                } else {
                    val effectiveValue = if (value is JsonNull) null else value
                    st.dataModel = setPointer(st.dataModel, path, effectiveValue)
                }
                continue
            }

            val ds = op["deleteSurface"] as? JsonObject
            if (ds != null) {
                val sid = ds["surfaceId"]?.jsonPrimitive?.contentOrNull
                if (!sid.isNullOrBlank()) {
                    surfaces.remove(sid)
                }
            }
        }
    }

    fun resolvePointer(root: JsonElement?, pointer: String?): JsonElement? {
        if (pointer.isNullOrEmpty() || pointer == "/") return root
        val segments = pointer.removePrefix("/").split("/")
        var cur: JsonElement? = root
        for (raw in segments) {
            val seg = raw.replace("~1", "/").replace("~0", "~")
            cur = when (cur) {
                is JsonObject -> cur[seg]
                is JsonArray -> seg.toIntOrNull()?.let { idx -> cur.getOrNull(idx) }
                else -> null
            }
            if (cur == null) return null
        }
        return cur
    }

    fun setPointer(root: JsonObject, pointer: String, value: JsonElement?): JsonObject {
        if (pointer.isEmpty() || pointer == "/") {
            return value as? JsonObject ?: root
        }
        val segments = pointer.removePrefix("/").split("/")
            .map { it.replace("~1", "/").replace("~0", "~") }
        return setPointerRecursive(root, segments, 0, value) as? JsonObject ?: root
    }

    private fun setPointerRecursive(
        current: JsonElement?,
        segments: List<String>,
        index: Int,
        value: JsonElement?,
    ): JsonElement {
        val key = segments[index]
        val obj = current as? JsonObject ?: JsonObject(emptyMap())
        val map = obj.toMutableMap()
        if (index == segments.lastIndex) {
            if (value == null) {
                map.remove(key)
            } else {
                map[key] = value
            }
        } else {
            map[key] = setPointerRecursive(obj[key], segments, index + 1, value)
        }
        return JsonObject(map)
    }

    fun bindingPath(raw: JsonElement?): String? {
        val obj = raw as? JsonObject ?: return null
        return (obj["@path"] ?: obj["path"])?.jsonPrimitive?.contentOrNull
    }

    fun evalValue(
        raw: JsonElement?,
        dataModel: JsonObject,
        scopeItem: JsonElement? = null,
    ): JsonElement? {
        if (raw == null || raw is JsonNull) return null
        if (raw is JsonObject) {
            val ptr = bindingPath(raw)
            if (ptr != null) {
                if (ptr.startsWith("/")) {
                    return resolvePointer(dataModel, ptr)
                }
                if (scopeItem != null) {
                    return resolvePointer(scopeItem, "/$ptr")
                }
                return null
            }
            if (raw.containsKey("@call") || raw.containsKey("call")) {
                return null
            }
        }
        return raw
    }

    fun evalString(
        raw: JsonElement?,
        dataModel: JsonObject,
        scopeItem: JsonElement? = null,
    ): String? {
        val resolved = evalValue(raw, dataModel, scopeItem) ?: return null
        if (resolved is JsonNull) return null
        return (resolved as? JsonPrimitive)?.contentOrNull ?: resolved.toString()
    }

    fun evalNumber(
        raw: JsonElement?,
        dataModel: JsonObject,
        scopeItem: JsonElement? = null,
    ): Double? {
        val resolved = evalValue(raw, dataModel, scopeItem) ?: return null
        return (resolved as? JsonPrimitive)?.doubleOrNull
            ?: (resolved as? JsonPrimitive)?.contentOrNull?.toDoubleOrNull()
    }

    fun evalBoolean(
        raw: JsonElement?,
        dataModel: JsonObject,
        scopeItem: JsonElement? = null,
    ): Boolean? {
        val resolved = evalValue(raw, dataModel, scopeItem) ?: return null
        return (resolved as? JsonPrimitive)?.booleanOrNull
            ?: (resolved as? JsonPrimitive)?.contentOrNull?.toBooleanStrictOrNull()
    }

    fun resolveChildren(
        childrenEl: JsonElement?,
        dataModel: JsonObject,
        scopeItem: JsonElement? = null,
    ): List<Pair<String, JsonElement?>> {
        if (childrenEl is JsonArray) {
            return childrenEl.mapNotNull { it.jsonPrimitive.contentOrNull }.map { it to scopeItem }
        }
        if (childrenEl is JsonObject) {
            val compId = childrenEl["componentId"]?.jsonPrimitive?.contentOrNull ?: return emptyList()
            val path = (childrenEl["@path"] ?: childrenEl["path"])?.jsonPrimitive?.contentOrNull
                ?: return emptyList()
            val arr = evalValue(JsonObject(mapOf("@path" to JsonPrimitive(path))), dataModel, scopeItem) as? JsonArray
                ?: return emptyList()
            return arr.map { item -> compId to item }
        }
        return emptyList()
    }

    fun resolveAction(
        surfaceId: String,
        actionEl: JsonElement?,
        dataModel: JsonObject,
        scopeItem: JsonElement? = null,
    ): A2uiResolvedAction? {
        val actionObj = actionEl as? JsonObject ?: return null
        val evtObj = (actionObj["event"] as? JsonObject) ?: actionObj
        val name = evtObj["name"]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotBlank() }
            ?: "user_action"
        val rawCtx = evtObj["context"] as? JsonObject
        val resolvedCtx = buildJsonObject {
            rawCtx?.forEach { (k, v) ->
                put(k, evalValue(v, dataModel, scopeItem) ?: JsonNull)
            }
        }
        return A2uiResolvedAction(
            name = name,
            surfaceId = surfaceId,
            context = resolvedCtx,
        )
    }

    private class MutableSurface(
        val surfaceId: String,
        var version: String = A2uiProtocolConstants.PROTOCOL_VERSION_V10,
        var catalogId: String? = null,
        val components: LinkedHashMap<String, JsonObject> = linkedMapOf(),
        var dataModel: JsonObject = JsonObject(emptyMap()),
    ) {
        fun toImmutable(): A2uiSurfaceModel = A2uiSurfaceModel(
            surfaceId = surfaceId,
            version = version,
            catalogId = catalogId,
            components = LinkedHashMap(components),
            dataModel = dataModel,
        )
    }
}
