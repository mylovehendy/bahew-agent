package com.saasagent.sdk.runtime

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class A2uiSurfaceEngineTest {
    @Test
    fun reducesA2uiV10SingleMessageAndIncrementalUpdatesAndBindings() {
        val opsJson = """
            [
              {
                "version": "1.0",
                "createSurface": {
                  "surfaceId": "week_review_w49",
                  "catalogId": "${A2uiProtocolConstants.UNIVERSAL_CATALOG_ID_V10}",
                  "components": [
                    {"id": "root", "component": "Column", "children": ["kpi_1", "items_list"]},
                    {"id": "kpi_1", "component": "KpiCard", "title": "Entries", "value": {"@path": "/stats/count"}},
                    {"id": "items_list", "component": "List", "children": {"componentId": "row_item", "path": "/entries"}},
                    {"id": "row_item", "component": "Text", "text": {"@path": "title"}}
                  ],
                  "dataModel": {
                    "stats": {"count": 4},
                    "entries": [
                      {"title": "Morning reflection"},
                      {"title": "Evening walk"}
                    ]
                  }
                }
              },
              {
                "version": "1.0",
                "updateDataModel": {
                  "surfaceId": "week_review_w49",
                  "path": "/stats/count",
                  "value": 5
                }
              }
            ]
        """.trimIndent()

        val act = ActivitySurfaceState(
            messageId = "a2ui-surface-run-1",
            activityType = "a2ui-surface",
            content = kotlinx.serialization.json.buildJsonObject {
                put("a2ui_operations", com.saasagent.sdk.protocol.SaasAgentJson.parseToJsonElement(opsJson) as JsonArray)
            },
        )
        val surfaces = A2uiSurfaceEngine.fromActivities(listOf(act))
        assertEquals(1, surfaces.size)
        val surface = surfaces.single()
        assertEquals("week_review_w49", surface.surfaceId)
        assertEquals("1.0", surface.version)

        val kpi = surface.components["kpi_1"]!!
        assertEquals(5.0, A2uiSurfaceEngine.evalNumber(kpi["value"], surface.dataModel)!!, 0.001)

        val children = A2uiSurfaceEngine.resolveChildren(
            surface.components["items_list"]!!["children"],
            surface.dataModel,
        )
        assertEquals(2, children.size)
        assertEquals(
            "Morning reflection",
            A2uiSurfaceEngine.evalString(
                surface.components["row_item"]!!["text"],
                surface.dataModel,
                children[0].second,
            ),
        )

        val updatedModel = A2uiSurfaceEngine.setPointer(
            surface.dataModel,
            "/form/note",
            JsonPrimitive("Saved"),
        )
        assertEquals(
            "Saved",
            A2uiSurfaceEngine.resolvePointer(updatedModel, "/form/note")?.jsonPrimitive?.content,
        )
    }

    @Test
    fun extractsAndStripsInlineA2uiJsonAndStreamingTails() {
        val rawComplete = """
            我查了这周 (2026-W49) 的记录。

            先把手里的事实整理给你看一下:

            <a2ui-json>
            [
              {
                "version": "v0.9",
                "createSurface": {
                  "surfaceId": "week_review_w49",
                  "catalogId": "${A2uiProtocolConstants.UNIVERSAL_CATALOG_ID_V09}"
                }
              },
              {
                "version": "v0.9",
                "updateComponents": {
                  "surfaceId": "week_review_w49",
                  "components": [
                    {"id": "root", "component": "Card", "child": "title_txt"},
                    {"id": "title_txt", "component": "Text", "text": "Week 49 Snapshot"}
                  ]
                }
              }
            ]
            </a2ui-json>
        """.trimIndent()

        val parsed = A2uiSurfaceEngine.extractAndStripFromText(rawComplete)
        assertFalse(parsed.cleanText.contains("<a2ui-json>"))
        assertTrue(parsed.cleanText.contains("先把手里的事实整理给你看一下:"))
        assertEquals(1, parsed.extractedSurfaces.size)
        assertEquals("week_review_w49", parsed.extractedSurfaces.single().surfaceId)
        assertNotNull(parsed.extractedSurfaces.single().components["title_txt"])

        val rawStreaming = "先把手里的事实整理给你看一下:\n\n<a2ui-json>\n[\n  {\"version\": \"1.0\""
        val streamingParsed = A2uiSurfaceEngine.extractAndStripFromText(rawStreaming)
        assertFalse(streamingParsed.cleanText.contains("<a2ui-json>"))
        assertEquals("先把手里的事实整理给你看一下:", streamingParsed.cleanText)
        assertTrue(streamingParsed.extractedSurfaces.isEmpty())
    }

    @Test
    fun resolvesActionAndHandlesDeleteSurface() {
        val ops = listOf(
            com.saasagent.sdk.protocol.SaasAgentJson.parseToJsonElement(
                """{"version":"1.0","createSurface":{"surfaceId":"s1","components":[{"id":"root","component":"Button","action":{"event":{"name":"open_entry","context":{"entry_id":{"@path":"/selectedId"}}}}}],"dataModel":{"selectedId":"ent_123"}}}""",
            ) as kotlinx.serialization.json.JsonObject,
        )
        val surface = A2uiSurfaceEngine.reduceOperations(ops).single()
        val action = A2uiSurfaceEngine.resolveAction(
            surface.surfaceId,
            surface.components["root"]!!["action"],
            surface.dataModel,
        )
        assertNotNull(action)
        assertEquals("open_entry", action!!.name)
        assertEquals("ent_123", action.context["entry_id"]?.jsonPrimitive?.content)

        val deleted = A2uiSurfaceEngine.reduceOperations(
            ops + listOf(
                com.saasagent.sdk.protocol.SaasAgentJson.parseToJsonElement(
                    """{"version":"1.0","deleteSurface":{"surfaceId":"s1"}}""",
                ) as kotlinx.serialization.json.JsonObject,
            ),
        )
        assertTrue(deleted.isEmpty())
        assertNull(A2uiSurfaceEngine.resolvePointer(surface.dataModel, "/missing"))
    }
}
