package com.stocksleep.app.data

import com.stocksleep.app.core.*
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

/** Production codec with JVM org.json. Does not exercise Android AtomicFile or a real phone. */
class MovementSnapshotTest {
    private val legacy = """
        {
          "schema":1,
          "rules":[
            {"id":"price","symbol":"AAPL","targetPrice":"100.00","direction":"lte","soundUri":"music",
             "enabled":true,"version":2,"activationId":"old","deleted":false,"syncState":"synced"},
            {"id":"removed","symbol":"MSFT","targetPrice":"001.2","direction":"gte","soundUri":"",
             "enabled":false,"version":3,"activationId":"deleted","deleted":true,"syncState":"pending"}
          ],
          "events":[{"dismissed":false,"receivedAt":1050,"event":{
            "eventId":"old-event","ruleId":"price","ruleVersion":2,"activationId":"old","symbol":"AAPL",
            "targetPrice":"100.00","direction":"lte","triggerPrice":"99.95","marketEventTime":1000,
            "detectedAt":1010,"expiresAt":301010}}],
          "acks":[{"eventId":"old-event","stage":"received"}],
          "scheduledTestId":"local","scheduledTestAt":5000,"scheduledTestSound":"music","lastSoundConfirmedAt":900
        }
    """.trimIndent()
    private val rule = AlarmRule("moving", "MSFT", null, "fall", "sound", enabled = true,
        activationId = "new", windowMinutes = 10, changePercent = "10.00", registeredAt = 1_800_000_000_000)
    private val event = AlarmEvent("new-event", rule.id, 1, "new", "MSFT", null, "90", "fall",
        rule.registeredAt + 100, rule.registeredAt + 100, rule.registeredAt + 300_100,
        windowMinutes = 10, changePercent = "10.00", referencePrice = "100.00", referenceMarketEventTime = rule.registeredAt)

    private fun mixed(): AlarmState {
        val prior = SnapshotCodec.decode(legacy)
        return AlarmStateMachine.accept(prior.copy(rules = prior.rules + rule), event, event.detectedAt).state
    }

    @Test fun schemaOneLoadsWithoutLosingTombstoneSoundAckOrPriorEvent() {
        val prior = SnapshotCodec.decode(legacy)
        assertEquals("100.00", prior.rules.first().targetPrice)
        assertTrue(prior.rules.last().deleted)
        assertEquals("001.2", prior.rules.last().targetPrice)
        assertEquals("music", prior.rules.first().soundUri)
        assertEquals("old-event", prior.ringing.single().eventId)
        assertNull(prior.ringing.single().referencePrice)
        assertEquals("USD", prior.ringing.single().currency)
        assertEquals(PendingAck("old-event", "received"), prior.pendingAcks.single())
        assertEquals("music", prior.scheduledTestSound)
        assertEquals(900L, prior.lastSoundConfirmedAt)
        val raw = SnapshotCodec.encode(prior)
        assertEquals(1, JSONObject(raw).getInt("schema"))
        assertFalse(raw.contains("windowMinutes"))
        assertFalse(raw.contains("changePercent"))
        assertEquals(prior, SnapshotCodec.decode(raw))
    }

    @Test fun mixedRulesAndDurableEventsSurviveWithoutPricePlaceholders() {
        val state = mixed()
        val encoded = SnapshotCodec.encode(state)
        val json = JSONObject(encoded)
        assertEquals(2, json.getInt("schema"))
        val row = json.getJSONArray("rules").getJSONObject(2)
        assertFalse(row.has("targetPrice"))
        assertEquals(10, row.get("windowMinutes"))
        assertEquals("10.00", row.get("changePercent"))
        val payload = json.getJSONArray("events").getJSONObject(1).getJSONObject("event")
        assertFalse(payload.has("targetPrice"))
        assertEquals("100.00", payload.get("referencePrice"))
        assertEquals(rule.registeredAt, payload.get("referenceMarketEventTime"))
        assertEquals(state, SnapshotCodec.decode(encoded))
        assertTrue(AlarmStateMachine.canResumeKnownEvent(SnapshotCodec.decode(encoded), event))
        val stopped = AlarmStateMachine.dismissAll(state) { "disarmed" }
        assertEquals(stopped, SnapshotCodec.decode(SnapshotCodec.encode(stopped)))
        assertTrue(stopped.ringing.isEmpty())
        assertFalse(AlarmStateMachine.canResumeKnownEvent(stopped, event))
    }

    @Test fun deletedMovementRetainsExactTombstoneWithoutRevivingTheAlarm() {
        val deleted = AlarmStateMachine.delete(mixed(), "moving", "tombstone")
        val restored = SnapshotCodec.decode(SnapshotCodec.encode(deleted))
        assertEquals(deleted, restored)
        assertEquals("old-event", restored.ringing.single().eventId)
        assertTrue(restored.rules.last().deleted)
        assertEquals("10.00", restored.rules.last().changePercent)
        assertTrue(restored.pendingAcks.contains(PendingAck("new-event", "dismissed")))
    }

    @Test fun partialOrCorruptedMovementSnapshotsFailClosed() {
        val original = SnapshotCodec.encode(mixed())
        val cases = listOf<(JSONObject) -> Unit>(
            { it.put("schema", 1) },
            { it.put("schema", 99) },
            { it.getJSONArray("rules").getJSONObject(2).put("targetPrice", "123") },
            { it.getJSONArray("rules").getJSONObject(2).put("windowMinutes", 10.1) },
            { it.getJSONArray("rules").getJSONObject(2).put("changePercent", 10) },
            { it.getJSONArray("rules").getJSONObject(2).put("changePercent", "8") },
            { it.getJSONArray("events").getJSONObject(1).put("receivedAt", event.expiresAt) },
            { it.getJSONArray("events").getJSONObject(1).getJSONObject("event").put("currency", "KRW") },
            { it.getJSONArray("events").getJSONObject(1).getJSONObject("event").put("isTest", true) },
            { it.getJSONArray("events").getJSONObject(1).getJSONObject("event").remove("referencePrice") },
            { it.getJSONArray("events").getJSONObject(1).getJSONObject("event").put("referencePrice", "80") },
            { it.getJSONArray("events").getJSONObject(1).getJSONObject("event").put("referenceMarketEventTime", event.marketEventTime + 1) }
        )
        for (change in cases) {
            val corrupted = JSONObject(original).also(change)
            assertThrows(Exception::class.java) { SnapshotCodec.decode(corrupted.toString()) }
        }
    }
}
