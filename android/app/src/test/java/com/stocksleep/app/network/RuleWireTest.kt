package com.stocksleep.app.network

import com.stocksleep.app.core.*
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

/** Real JSON request / response codec with synthetic data only, no HTTP or Firebase I/O. */
class RuleWireTest {
    private val target = AlarmRule("r", "AAPL", "111.500", "gte", enabled = true, activationId = "a")
    private val movement = target.copy(direction = "rise", targetPrice = null, changePercent = "2.00", windowMinutes = 5)
    private val common = setOf("symbol", "currency", "direction", "version", "activation_id", "enabled", "deleted")
    private val registeredAt = 1_800_000_000_000L

    private fun response(rule: AlarmRule): JSONObject = JSONObject().put("rule", ruleBody(rule)
        .put("rule_id", rule.id).put("registered_at", registeredAt).put("triggered", false))
        .put("monitoring", true).put("is_test", false).put("instrument_validated", true)

    @Test fun targetPutHasExactlyTheOriginalKeys() {
        for (direction in listOf("lte", "gte")) {
            val rule = target.copy(direction = direction)
            val json = JSONObject(ruleBody(rule).toString())
            assertEquals(common + "target_price", json.keys().asSequence().toSet())
            assertEquals("111.500", json.get("target_price"))
            assertEquals(direction, json.get("direction"))
            assertEquals(RuleReceipt(true, true, false, registeredAt), ruleReceipt(rule, response(rule)))
        }
    }

    @Test fun movementPutAndDeleteUseOnlyIntegerWindowAndStringPercent() {
        for (direction in listOf("rise", "fall")) {
            val rule = movement.copy(direction = direction)
            val tombstone = AlarmStateMachine.delete(AlarmState(rules = listOf(rule)), "r", "deleted").rules.single()
            for (row in listOf(rule, tombstone)) {
                val json = JSONObject(ruleBody(row).toString())
                assertEquals(common + setOf("window_minutes", "change_percent"), json.keys().asSequence().toSet())
                assertEquals(5, json.get("window_minutes"))
                assertEquals("2.00", json.get("change_percent"))
                assertEquals(row.enabled, json.get("enabled"))
                assertEquals(row.deleted, json.get("deleted"))
                assertEquals(row.version, json.getLong("version"))
                assertEquals(row.activationId, json.get("activation_id"))
                assertEquals(registeredAt, ruleReceipt(row, JSONObject(response(row).toString())).registeredAt)
            }
        }
    }

    @Test fun serverIdentityTypeAndConditionMustAllMatchBeforeSynced() {
        for ((key, value) in mapOf(
            "rule_id" to "other", "version" to "1", "activation_id" to "old", "enabled" to false, "deleted" to true,
            "symbol" to "MSFT", "currency" to "KRW", "direction" to "fall", "window_minutes" to "5",
            "change_percent" to 2, "target_price" to JSONObject.NULL, "reference_price" to "20", "registered_at" to 0
        )) {
            val result = response(movement)
            result.getJSONObject("rule").put(key, value)
            assertThrows(Exception::class.java) { ruleReceipt(movement, result) }
        }
        val wrongCondition = response(movement)
        wrongCondition.getJSONObject("rule").put("window_minutes", 10)
        assertThrows(IllegalStateException::class.java) { ruleReceipt(movement, wrongCondition) }
        assertThrows(IllegalStateException::class.java) { ruleReceipt(movement.copy(registeredAt = 5), response(movement)) }
        val mixed = response(target)
        mixed.getJSONObject("rule").put("change_percent", JSONObject.NULL)
        assertThrows(IllegalStateException::class.java) { ruleReceipt(target, mixed) }
    }

    @Test fun consumedOffResponseDoesNotRearmOrClaimMonitoring() {
        val result = response(movement)
        result.getJSONObject("rule").put("triggered", true).put("enabled", false)
        val receipt = ruleReceipt(movement, result)
        assertFalse(receipt.monitoring)
        assertTrue(receipt.triggered)
        val local = AlarmStateMachine.markSynced(AlarmState(rules = listOf(movement)), "r", 1, "a", receipt.monitoring,
            registeredAt + 1, receipt.registeredAt)
        assertTrue(local.rules.single().enabled)
        assertEquals("a", local.rules.single().activationId)
        assertFalse(local.rules.single().monitoring)
    }

    @Test fun testModeAndMistypedBooleansDoNotClaimMonitoring() {
        assertFalse(ruleReceipt(movement, response(movement).put("is_test", true)).monitoring)
        assertFalse(ruleReceipt(movement, response(movement).put("is_test", "false")).monitoring)
        assertFalse(ruleReceipt(movement, response(movement).put("monitoring", "true")).monitoring)
        assertFalse(ruleReceipt(movement, response(movement).put("instrument_validated", "true")).instrumentValidated)
    }
}
