package com.stocksleep.app.core

import org.junit.Assert.*
import org.junit.Test

/** In-memory FCM data, not a delivery, provider, Android audio or lock-screen test. */
class MovementTest {
    private val now = 1_800_000_000_000L
    private val rule = AlarmRule("r", "AAPL", null, "rise", enabled = true, activationId = "a",
        windowMinutes = 5, changePercent = "2.50")
    private val data = mapOf(
        "event_id" to "e", "rule_id" to "r", "rule_version" to "1", "activation_id" to "a",
        "symbol" to "AAPL", "currency" to "USD", "direction" to "rise", "window_minutes" to "5",
        "change_percent" to "2.50", "reference_price" to "100", "reference_market_event_time" to (now - 300_000).toString(),
        "trigger_price" to "102.50", "market_event_time" to now.toString(), "detected_at" to now.toString(),
        "expires_at" to (now + 300_000).toString(), "is_test" to "false"
    )
    private val rise = EventParser.parse(data)
    private val fall = EventParser.parse(data + mapOf("direction" to "fall", "trigger_price" to "97.50"))

    private fun receive(event: AlarmEvent, current: AlarmRule = rule, at: Long = now) =
        AlarmStateMachine.accept(AlarmState(rules = listOf(current)), event, at)
    private fun reject(event: AlarmEvent, current: AlarmRule = rule) {
        val decision = receive(event, current)
        assertFalse(event.toString(), decision.accepted)
        assertTrue(decision.state.ringing.isEmpty())
        assertEquals(listOf(PendingAck(event.eventId, "suppressed")), decision.state.pendingAcks)
    }
    private fun badData(payload: Map<String, String>) {
        assertThrows(IllegalArgumentException::class.java) { EventParser.parse(payload) }
    }

    @Test fun saveHasMutuallyExclusiveShapesAndBounds() {
        fun save(direction: String, target: String?, minutes: Int?, percent: String?) =
            AlarmStateMachine.save(AlarmState(), null, "aapl", target, direction, "music", false, minutes, percent).second
        for (minutes in listOf(1, 390)) {
            val saved = save("rise", null, minutes, "999999999999.999999999999")
            assertEquals(minutes, saved.windowMinutes)
            assertNull(saved.targetPrice)
            assertTrue(saved.enabled && !saved.monitoring && saved.syncState == "pending")
        }
        assertEquals("99.999999999999", save("fall", null, 5, "99.999999999999").changePercent)
        for (value in listOf(null, -1, 0, 391, Int.MAX_VALUE)) {
            assertThrows(IllegalArgumentException::class.java) { save("rise", null, value, "2") }
        }
        for (value in listOf(null, "", "0", "0.0", "-1", "+1", "1.", ".2", "01", "1.0000000000001", "1234567890123",
            " 2", "1e2", "2%", "NaN", "1,2")) {
            assertThrows(IllegalArgumentException::class.java) { save("rise", null, 5, value) }
        }
        assertThrows(IllegalArgumentException::class.java) { save("fall", null, 5, "100.0") }
        assertThrows(IllegalArgumentException::class.java) { save("rise", "1", 5, "2") }
        assertThrows(IllegalArgumentException::class.java) { save("lte", "1", 5, null) }
        assertThrows(IllegalArgumentException::class.java) { save("gte", "1", null, "2") }
        assertThrows(IllegalArgumentException::class.java) { save("unknown", "1", null, null) }
    }

    @Test fun noPartialPastedInputsOrIntegerOverflow() {
        for (value in listOf("0", "01", "+2", "1.0", "391", "2147483649", "1 ", "12m", "١")) {
            assertThrows(IllegalArgumentException::class.java) { Validation.windowMinutes(value) }
        }
        for (value in listOf("1.2345678901234", "1234567890123", "01.00", "123456789012.1234567890123")) {
            assertThrows(IllegalArgumentException::class.java) { Validation.price(value) }
        }
    }

    @Test fun exactBoundaryAndEarlierThanFullWindowAndSameMillisecond() {
        for (elapsed in listOf(0L, 1L, 299_999L, 300_000L)) {
            assertTrue(receive(rise.copy(referenceMarketEventTime = now - elapsed)).accepted)
            assertTrue(receive(fall.copy(referenceMarketEventTime = now - elapsed), rule.copy(direction = "fall")).accepted)
        }
        reject(rise.copy(referenceMarketEventTime = now - 300_001))
        reject(rise.copy(referenceMarketEventTime = now + 1))
        reject(rise.copy(referenceMarketEventTime = 0))
        reject(rise.copy(referenceMarketEventTime = null))
        reject(rise.copy(referencePrice = null))
        reject(rise.copy(referencePrice = "0"))
        reject(rise.copy(referencePrice = "99", referenceMarketEventTime = Long.MIN_VALUE))
    }

    @Test fun exactLargeCrossProductsDoNotRoundUpToAFalseAlert() {
        // A 0.000000000001% move on 900 billion dollars is exactly $0.009.
        val smallest = rule.copy(changePercent = "0.000000000001")
        val up = rise.copy(referencePrice = "900000000000.000000000000", changePercent = smallest.changePercent,
            triggerPrice = "900000000000.009000000000")
        val down = up.copy(direction = "fall", triggerPrice = "899999999999.991000000000")
        assertTrue(receive(up, smallest).accepted)
        reject(up.copy(triggerPrice = "900000000000.008999999999"), smallest)
        assertTrue(receive(down, smallest.copy(direction = "fall")).accepted)
        reject(down.copy(triggerPrice = "899999999999.991000000001"), smallest.copy(direction = "fall"))
        val huge = rise.copy(referencePrice = "1" + "0".repeat(99), triggerPrice = "1025" + "0".repeat(96))
        assertTrue(receive(huge).accepted)
        reject(huge.copy(triggerPrice = "1024" + "9".repeat(96)))
    }

    @Test fun crossProductMustNotLoseTheLastDigitOfTheReference() {
        val event = rise.copy(referencePrice = "800000000000.000000000001", triggerPrice = "820000000000.000000000001")
        reject(event)
        assertTrue(receive(event.copy(triggerPrice = "820000000000.000000000002")).accepted)
        assertTrue(receive(rise.copy(changePercent = "2.5000")).accepted)
        reject(rise.copy(triggerPrice = "102.499999999999"))
        reject(rise.copy(triggerPrice = "97.50"))
        reject(fall.copy(triggerPrice = "97.500000000001"), rule.copy(direction = "fall"))
        reject(fall.copy(triggerPrice = "102.50"), rule.copy(direction = "fall"))
    }

    @Test fun payloadCannotRedefineRuleOrSwitchFromPriceToMovement() {
        reject(rise.copy(changePercent = "1"))
        reject(rise.copy(windowMinutes = 6))
        reject(rise.copy(currency = "KRW"))
        reject(rise.copy(symbol = "MSFT"))
        reject(rise.copy(targetPrice = "1"))
        reject(rise.copy(ruleVersion = 2))
        reject(rise.copy(activationId = "other"))
        reject(fall)
        reject(rise, rule.copy(targetPrice = "102.50", direction = "gte", changePercent = null, windowMinutes = null))
        assertFalse(AlarmStateMachine.accept(AlarmState(), rise.copy(isLocalTest = true, isTest = true, expiresAt = now + 60_000), now).accepted)
    }

    @Test fun fcmRequiresExactFieldsAndCanonicalNumbers() {
        for (key in data.keys) badData(data - key)
        for (name in listOf("target_price", "unexpected", "is_local_test")) badData(data + (name to "1"))
        for (key in listOf("rule_version", "window_minutes", "reference_market_event_time", "market_event_time", "detected_at", "expires_at")) {
            for (value in listOf("0", "1.0", "-1", "+1", "01", "9223372036854775808")) badData(data + (key to value))
        }
        for (key in listOf("reference_price", "trigger_price", "change_percent")) {
            for (value in listOf("0.0", " 1", "1 ", "1E2", "+1", "-1", ".5", "01.00", "1".repeat(129)))
                badData(data + (key to value))
        }
        badData(data + ("direction" to "lte"))
        badData(data + ("direction" to "up"))
        badData(data + ("window_minutes" to "391"))
        badData(data + mapOf("direction" to "fall", "change_percent" to "100"))
        badData(data + ("event_id" to "../ack"))
        val target = data - listOf("reference_price", "reference_market_event_time", "change_percent", "window_minutes") +
            mapOf("direction" to "gte", "target_price" to "100")
        assertNull(EventParser.parse(target).referencePrice)
        for (field in data.keys - target.keys) badData(target + (field to data.getValue(field)))
    }

    @Test fun liveAndRemoteTestKeepDistinctReceptionDeadlines() {
        val test = EventParser.parse(data + mapOf("is_test" to "true", "expires_at" to (now + 60_000).toString()))
        assertTrue(receive(rise, at = now + 299_999).accepted)
        assertFalse(receive(rise, at = now + 300_000).accepted)
        assertTrue(receive(test, at = now + 59_999).accepted)
        assertFalse(receive(test, at = now + 60_000).accepted)
        reject(test.copy(isTest = false))
        reject(rise.copy(isTest = true))
        reject(rise.copy(expiresAt = now + 300_001))
        reject(rise.copy(marketEventTime = now + 1001))
        reject(rise.copy(detectedAt = Long.MAX_VALUE, expiresAt = Long.MAX_VALUE))
        val priceRule = rule.copy(direction = "lte", targetPrice = "100", windowMinutes = null, changePercent = null)
        val priceEvent = AlarmEvent("p", "r", 1, "a", "AAPL", "100", "99", "lte", now, now, now + 60_000)
        reject(priceEvent, priceRule)
        assertTrue(receive(priceEvent.copy(isTest = true), priceRule).accepted)
    }

    @Test fun registrationIsInclusiveAndCannotLeakToANewActivation() {
        val registered = rule.copy(registeredAt = now - 300_000)
        assertTrue(receive(rise, registered).accepted)
        reject(rise, registered.copy(registeredAt = registered.registeredAt + 1))
        val off = AlarmStateMachine.setEnabled(AlarmState(rules = listOf(registered)), "r", false, "off")
        val on = AlarmStateMachine.setEnabled(off, "r", true, "on")
        assertEquals(0L, on.rules.single().registeredAt)
        assertFalse(AlarmStateMachine.accept(on, rise, now).accepted)
        val synced = AlarmStateMachine.markSynced(on, "r", 3, "on", true, now, now - 10)
        assertEquals(now - 10, synced.rules.single().registeredAt)
        assertFalse(AlarmStateMachine.accept(synced, rise.copy(ruleVersion = 3, activationId = "on"), now).accepted)
    }

    @Test fun oncePerActivationAndOnlyExactUndismissedDuplicatesCanResumeAfterExpiry() {
        val ringing = receive(rise).state
        assertTrue(AlarmStateMachine.canResumeKnownEvent(ringing, rise))
        assertFalse(AlarmStateMachine.canResumeKnownEvent(ringing, rise.copy(referencePrice = "99")))
        val duplicate = AlarmStateMachine.accept(ringing, rise.copy(eventId = "another"), now)
        assertFalse(duplicate.accepted)
        assertEquals(listOf(rise), duplicate.state.ringing)
        val expired = AlarmStateMachine.accept(ringing, rise, now + 400_000).state
        assertTrue(AlarmStateMachine.canResumeKnownEvent(expired, rise))
        val stopped = AlarmStateMachine.dismissAll(expired) { "dismissed" }
        assertFalse(stopped.rules.single().enabled)
        assertTrue(stopped.ringing.isEmpty())
        assertFalse(AlarmStateMachine.canResumeKnownEvent(stopped, rise))
    }

    @Test fun editsPreserveOffResetRegistrationAndInvalidateOlderEvents() {
        val ringing = receive(rise).state
        val (target, targetRule) = AlarmStateMachine.save(ringing, "r", "AAPL", "101", "gte", "sound", true) { "target" }
        assertTrue(target.ringing.isEmpty())
        assertTrue(target.pendingAcks.contains(PendingAck("e", "dismissed")))
        assertNull(targetRule.windowMinutes)
        assertNull(targetRule.changePercent)
        val off = AlarmStateMachine.setEnabled(target, "r", false, "off")
        val (changed, edited) = AlarmStateMachine.save(off, "r", "AAPL", null, "fall", "sound", true, 20, "3") { "fall" }
        assertNull(edited.targetPrice)
        assertEquals("fall", edited.activationId)
        assertEquals(4L, edited.version)
        assertFalse(edited.enabled)
        assertFalse(AlarmStateMachine.accept(changed, rise, now).accepted)
        val deleted = AlarmStateMachine.delete(changed, "r", "deleted")
        assertTrue(deleted.rules.single().deleted)
        assertEquals(edited.condition, deleted.rules.single().condition)
        assertFalse(AlarmStateMachine.accept(deleted, fall, now).accepted)
    }

    @Test fun labelsSeparateConfiguredPercentFromDollarReferenceAndTrigger() {
        assertEquals("최근 5분 최저가 대비 2.50% 이상 급등", rule.condition.description())
        assertEquals("최근 5분 최고가 대비 2.50% 이상 급락", fall.condition.description())
        assertEquals("AAPL 급락", fall.alertTitle())
        assertEquals("REMOTE TEST · AAPL 급등", rise.copy(isTest = true).alertTitle())
        assertEquals("최근 5분 최고가 대비 2.50% 이상 급락 · 기준 최고가 $100 · 감지 가격 $97.50 (USD)", fall.alertDetails())
        assertEquals("$100 이하", AlarmCondition("lte", "100", null, null).description())
        assertEquals("$100 이상", AlarmCondition("gte", "100", null, null).description())
    }
}
