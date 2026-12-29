package com.stocksleep.app.core

import org.junit.Assert.*
import org.junit.Test

class AlarmStateMachineTest {
    private val now = 1_700_000_000_000L
    private val rule = AlarmRule("rule-1", "SES", "0.7000", enabled = true, activationId = "activation-1")
    private fun state() = AlarmState(rules = listOf(rule))
    private fun event(id: String = "event-1") = AlarmEvent(id, rule.id, rule.version, rule.activationId, rule.symbol,
        rule.targetPrice, "0.6999", rule.direction, now - 10, now, now + 300_000)
    private fun accepted() = AlarmStateMachine.accept(state(), event(), now).state

    @Test fun crossingBelowTriggersWithExactDecimals() {
        val decision = AlarmStateMachine.accept(state(), event().copy(triggerPrice = "0.699999999999"), now)
        assertTrue(decision.accepted); assertEquals(1, decision.state.ringing.size)
        assertEquals("received", decision.state.pendingAcks.single().stage)
    }
    @Test fun exactBoundaryAcceptedWithoutRounding() {
        assertTrue(AlarmStateMachine.accept(state(), event().copy(triggerPrice = "0.700000000000"), now).accepted)
        assertFalse(AlarmStateMachine.accept(state(), event().copy(triggerPrice = "0.700000000001"), now).accepted)
    }
    @Test fun upwardDirectionAndJump() {
        val up = rule.copy(direction = "gte", targetPrice = "100")
        val e = event().copy(direction = "gte", targetPrice = "100", triggerPrice = "101.0000001")
        assertTrue(AlarmStateMachine.accept(AlarmState(rules = listOf(up)), e, now).accepted)
        assertFalse(AlarmStateMachine.accept(AlarmState(rules = listOf(up)), e.copy(triggerPrice = "99.999999999"), now).accepted)
    }
    @Test fun duplicateHasNoSecondEventOrAck() {
        val initial = accepted()
        val next = AlarmStateMachine.accept(initial, event(), now + 5)
        assertFalse(next.accepted); assertEquals(1, next.state.events.size); assertEquals(initial.pendingAcks, next.state.pendingAcks)
    }
    @Test fun anotherEventIdCannotTriggerSameActivationTwice() {
        val next = AlarmStateMachine.accept(accepted(), event("different-event"), now + 5)
        assertFalse(next.accepted); assertEquals(1, next.state.ringing.size)
        assertTrue(next.state.pendingAcks.contains(PendingAck("different-event", "suppressed")))
    }
    @Test fun duplicateCanRecoverCrashBeforePlaybackWithoutAnotherEvent() {
        val durableReceived = accepted()
        assertEquals(0L, durableReceived.events.single().playbackRequestedAt)
        val duplicate = AlarmStateMachine.accept(durableReceived, event(), now + 5)
        assertFalse(duplicate.accepted)
        assertTrue(AlarmStateMachine.canResumeKnownEvent(duplicate.state, event()))
        assertEquals(1, duplicate.state.events.size)
        val requested = AlarmStateMachine.recordPlayback(duplicate.state, now + 10)
        assertEquals(1, requested.events.size)
        assertEquals(1, requested.pendingAcks.count { it.stage == "playback_requested" })
    }
    @Test fun dismissedOffDeletedAndAlteredDuplicatesCannotRecover() {
        val durableReceived = accepted()
        val dismissed = AlarmStateMachine.dismissAll(durableReceived) { "new" }
        val off = AlarmStateMachine.setEnabled(durableReceived, rule.id, false, "off")
        val deleted = AlarmStateMachine.delete(durableReceived, rule.id, "deleted")
        assertFalse(AlarmStateMachine.canResumeKnownEvent(dismissed, event()))
        assertFalse(AlarmStateMachine.canResumeKnownEvent(off, event()))
        assertFalse(AlarmStateMachine.canResumeKnownEvent(deleted, event()))
        assertFalse(AlarmStateMachine.canResumeKnownEvent(durableReceived, event().copy(triggerPrice = "0.6998")))
        assertFalse(AlarmStateMachine.canResumeKnownEvent(durableReceived, event("changed-id")))
    }
    @Test fun stopIsTerminalAndDisablesOnlyTriggeredRule() {
        val another = rule.copy(id = "other", symbol = "AAPL", activationId = "other-activation")
        val withAnother = accepted().copy(rules = listOf(rule, another))
        val stopped = AlarmStateMachine.dismissAll(withAnother) { "new-activation" }
        assertTrue(stopped.ringing.isEmpty()); assertTrue(stopped.events.single().dismissed)
        assertFalse(stopped.rules.first { it.id == rule.id }.enabled)
        assertTrue(stopped.rules.first { it.id == another.id }.enabled)
        assertTrue(stopped.pendingAcks.contains(PendingAck("event-1", "dismissed")))
        assertFalse(AlarmStateMachine.accept(stopped, event(), now + 10).accepted)
        assertFalse(AlarmStateMachine.accept(stopped, event("late-new-id"), now + 10).accepted)
    }
    @Test fun stopReceiptCannotBeReplacedByLaterPlaybackRequest() {
        val stopped = AlarmStateMachine.dismissAll(accepted()) { "new" }
        val lateRequest = AlarmStateMachine.recordPlayback(stopped, now + 5)
        assertEquals(stopped.events, lateRequest.events)
        assertEquals(stopped.pendingAcks, lateRequest.pendingAcks)
    }
    @Test fun offInvalidatesVersionActivationAndAudioState() {
        val off = AlarmStateMachine.setEnabled(accepted(), rule.id, false, "off-activation")
        val current = off.rules.single()
        assertFalse(current.enabled); assertEquals(2L, current.version); assertEquals("off-activation", current.activationId)
        assertTrue(off.ringing.isEmpty()); assertFalse(AlarmStateMachine.accept(off, event(), now).accepted)
    }
    @Test fun rearmCannotAcceptPriorActivation() {
        val off = AlarmStateMachine.setEnabled(state(), rule.id, false, "off")
        val rearmed = AlarmStateMachine.setEnabled(off, rule.id, true, "rearmed")
        assertFalse(AlarmStateMachine.accept(rearmed, event(), now).accepted)
        assertTrue(AlarmStateMachine.accept(rearmed, event("rearmed-event").copy(ruleVersion = 3, activationId = "rearmed"), now).accepted)
    }
    @Test fun deletedRuleRemainsAsPendingTombstone() {
        val deleted = AlarmStateMachine.delete(accepted(), rule.id, "deleted-activation")
        assertTrue(deleted.rules.single().deleted); assertFalse(deleted.rules.single().enabled)
        assertEquals("pending", deleted.rules.single().syncState); assertEquals(2L, deleted.rules.single().version)
        assertTrue(deleted.ringing.isEmpty()); assertFalse(AlarmStateMachine.accept(deleted, event("after-delete"), now).accepted)
        assertEquals(deleted, AlarmStateMachine.delete(deleted, rule.id, "unneeded"))
    }
    @Test fun editingOffRulePreservesOff() {
        val off = state().copy(rules = listOf(rule.copy(enabled = false)))
        val (edited, saved) = AlarmStateMachine.save(off, rule.id, "SES", "0.65", "lte", "", false) { "edit-activation" }
        assertFalse(saved.enabled); assertEquals(2L, saved.version); assertEquals(saved, edited.rules.single())
    }
    @Test fun editChangesIdentityAndInvalidatesRingingEvent() {
        val (next, saved) = AlarmStateMachine.save(accepted(), rule.id, "AAPL", "200", "gte", "sound", true) { "edit" }
        assertTrue(next.ringing.isEmpty()); assertEquals("AAPL", saved.symbol); assertEquals(2L, saved.version)
        assertFalse(AlarmStateMachine.accept(next, event("old-edit"), now).accepted)
    }
    @Test fun cannotEditDeletedTombstone() {
        val deleted = AlarmStateMachine.delete(state(), rule.id, "deleted")
        assertThrows(IllegalStateException::class.java) { AlarmStateMachine.save(deleted, rule.id, "SES", "1", "lte", "", false) }
    }
    @Test fun localPendingRuleDoesNotClaimMonitoring() {
        val (_, saved) = AlarmStateMachine.save(AlarmState(), null, " ses ", "0.7000", "lte", "", false) { "new" }
        assertTrue(saved.enabled); assertEquals("pending", saved.syncState); assertFalse(saved.monitoring); assertFalse(saved.instrumentValidated)
    }
    @Test fun storedServer200DoesNotMeanMonitoringOrInstrumentValidation() {
        val acknowledged = AlarmStateMachine.markSynced(state(), rule.id, 1, rule.activationId, false, now).rules.single()
        assertEquals("synced", acknowledged.syncState); assertFalse(acknowledged.monitoring); assertFalse(acknowledged.instrumentValidated)
    }
    @Test fun obsoleteServerResponseCannotUndoLocalOffOrDeletion() {
        val off = AlarmStateMachine.setEnabled(state(), rule.id, false, "off")
        assertEquals(off, AlarmStateMachine.markSynced(off, rule.id, 1, rule.activationId, true, now))
        val deleted = AlarmStateMachine.delete(state(), rule.id, "deleted")
        assertEquals(deleted, AlarmStateMachine.markSynced(deleted, rule.id, 1, rule.activationId, true, now))
    }
    @Test fun serverConsumedStateDoesNotOverwriteLocalIntentBeforeDelivery() {
        val registered = AlarmStateMachine.markSynced(state(), rule.id, 1, rule.activationId, false, now)
        assertTrue(registered.rules.single().enabled)
        assertTrue(AlarmStateMachine.accept(registered, event(), now).accepted)
    }
    @Test fun expiryIsReceptionGateNotAnAutomaticRingTimeout() {
        assertFalse(AlarmStateMachine.accept(state(), event().copy(expiresAt = now), now).accepted)
        val ongoing = accepted()
        assertEquals(1, ongoing.ringing.size) // No reducer timer terminates this when event delivery expiry passes.
        val duplicate = AlarmStateMachine.accept(ongoing, event(), now + 1_000_000)
        assertFalse(duplicate.accepted); assertEquals(1, duplicate.state.ringing.size)
    }
    @Test fun serverFiveMinuteExpiryAllowsReceptionAfterOneMinuteAndBeforeDeadline() {
        val data = mapOf("event_id" to "five-minute", "rule_id" to rule.id, "rule_version" to rule.version.toString(),
            "activation_id" to rule.activationId, "symbol" to rule.symbol, "currency" to "USD", "target_price" to requireNotNull(rule.targetPrice),
            "trigger_price" to "0.6999", "direction" to rule.direction, "market_event_time" to (now - 10).toString(),
            "detected_at" to now.toString(), "expires_at" to (now + 300_000).toString(), "is_test" to "false")
        val parsed = EventParser.parse(data)
        assertEquals(now + 300_000, parsed.expiresAt)
        listOf(now + 60_001, now + 299_999).forEach { receivedAt ->
            val received = AlarmStateMachine.accept(state(), parsed, receivedAt)
            assertTrue(received.accepted)
            assertEquals(receivedAt, received.state.events.single().receivedAt)
            assertEquals(listOf(parsed), received.state.ringing)
        }
    }
    @Test fun firstReceptionAtOrAfterFiveMinuteExpiryIsSuppressed() {
        val delayed = event("five-minute-expired").copy(expiresAt = now + 300_000)
        listOf(now + 300_000, now + 300_001).forEach { receivedAt ->
            val rejected = AlarmStateMachine.accept(state(), delayed, receivedAt)
            assertFalse(rejected.accepted)
            assertEquals("수신 시 유효기간 만료", rejected.reason)
            assertTrue(rejected.state.ringing.isEmpty())
            assertTrue(rejected.state.events.isEmpty())
            assertEquals(listOf(PendingAck(delayed.eventId, "suppressed")), rejected.state.pendingAcks)
        }
    }
    @Test fun fiveMinuteEventAlreadyPlayingSurvivesExpiryAndStopsOnlyOnDismissal() {
        val delayed = event("five-minute-playing").copy(expiresAt = now + 300_000)
        val receivedAt = now + 299_999
        val received = AlarmStateMachine.accept(state(), delayed, receivedAt).state
        val requested = AlarmStateMachine.recordPlayback(received, receivedAt)
        val playing = requested.copy(events = requested.events.map { it.copy(audioStartedAt = receivedAt) })
        val afterExpiry = AlarmStateMachine.accept(playing, delayed, now + 600_000)
        assertFalse(afterExpiry.accepted)
        assertEquals(playing.events, afterExpiry.state.events)
        assertEquals(listOf(delayed), afterExpiry.state.ringing)
        assertTrue(AlarmStateMachine.canResumeKnownEvent(afterExpiry.state, delayed))
        val stopped = AlarmStateMachine.dismissAll(afterExpiry.state) { "dismissed-after-expiry" }
        assertTrue(stopped.ringing.isEmpty())
        assertFalse(AlarmStateMachine.canResumeKnownEvent(stopped, delayed))
        assertTrue(stopped.pendingAcks.contains(PendingAck(delayed.eventId, "dismissed")))
    }
    @Test fun malformedTimeAndCurrencyFailClosed() {
        assertFalse(AlarmStateMachine.accept(state(), event().copy(detectedAt = now + 120_001), now).accepted)
        assertFalse(AlarmStateMachine.accept(state(), event().copy(expiresAt = now - 1), now).accepted)
        assertFalse(AlarmStateMachine.accept(state(), event().copy(currency = "KRW"), now).accepted)
    }
    @Test fun wrongIdentityAndContentCannotRing() {
        assertFalse(AlarmStateMachine.accept(state(), event().copy(ruleVersion = 2), now).accepted)
        assertFalse(AlarmStateMachine.accept(state(), event().copy(activationId = "other"), now).accepted)
        assertFalse(AlarmStateMachine.accept(state(), event().copy(symbol = "AAPL"), now).accepted)
        assertFalse(AlarmStateMachine.accept(state(), event().copy(targetPrice = "0.8"), now).accepted)
        assertFalse(AlarmStateMachine.accept(state(), event().copy(direction = "gte"), now).accepted)
    }
    @Test fun concurrentRulesShareActiveSetAndAllStop() {
        val other = rule.copy(id = "other", symbol = "AAPL", activationId = "other-activation")
        val first = AlarmStateMachine.accept(AlarmState(rules = listOf(rule, other)), event(), now).state
        val second = AlarmStateMachine.accept(first, event("other-event").copy(ruleId = other.id, symbol = other.symbol, activationId = other.activationId), now).state
        assertEquals(2, second.ringing.size)
        val stopped = AlarmStateMachine.dismissAll(second) { "new" }
        assertTrue(stopped.ringing.isEmpty()); assertTrue(stopped.rules.none { it.enabled })
    }
    @Test fun oneRuleOffPreservesAnotherRingingEvent() {
        val other = rule.copy(id = "other", activationId = "other-act")
        val otherEvent = event("other-event").copy(ruleId = "other", activationId = "other-act")
        val both = AlarmStateMachine.accept(accepted().copy(rules = listOf(rule, other)), otherEvent, now).state
        val off = AlarmStateMachine.setEnabled(both, rule.id, false, "off")
        assertEquals(listOf(otherEvent), off.ringing)
    }
    @Test fun localTestHasNoServerAckOrFakeStockRule() {
        val local = event().copy(ruleId = "__local_test__", isTest = true, isLocalTest = true, expiresAt = now + 60_000)
        val received = AlarmStateMachine.accept(AlarmState(), local, now)
        assertTrue(received.accepted); assertTrue(received.state.rules.isEmpty()); assertTrue(received.state.pendingAcks.isEmpty())
        val stopped = AlarmStateMachine.dismissAll(received.state) { "new" }
        assertTrue(stopped.ringing.isEmpty()); assertTrue(stopped.pendingAcks.isEmpty())
    }
    @Test fun priceAndPairingValidation() {
        assertEquals("0.000000000001", Validation.price("0.000000000001"))
        listOf("0", "-1", "NaN", "1e2", "1,000", "1.0000000000001").forEach { bad -> assertThrows(IllegalArgumentException::class.java) { Validation.price(bad) } }
        assertEquals("https://example.com", Validation.serverUrl("https://example.com/", false))
        assertThrows(IllegalArgumentException::class.java) { Validation.serverUrl("http://example.com", true) }
        assertThrows(IllegalArgumentException::class.java) { Validation.serverUrl("https://secret@example.com", false) }
        assertThrows(IllegalArgumentException::class.java) { Validation.serverUrl("http://127.0.0.1:8000", false) }
        assertEquals("http://127.0.0.1:8000", Validation.serverUrl("http://127.0.0.1:8000/", true))
    }
    @Test fun parserRequiresExplicitExpiryAndTestFlagAndNeverSetsLocalSource() {
        val data = mapOf("event_id" to "event-1", "rule_id" to "rule-1", "rule_version" to "1", "activation_id" to "activation-1",
            "symbol" to "SES", "currency" to "USD", "target_price" to "0.7000", "trigger_price" to "0.6999", "direction" to "lte",
            "market_event_time" to (now - 10).toString(), "detected_at" to now.toString(), "expires_at" to (now + 300_000).toString(), "is_test" to "false")
        assertEquals(event(), EventParser.parse(data))
        assertFalse(EventParser.parse(data).isLocalTest)
        assertThrows(IllegalArgumentException::class.java) { EventParser.parse(data + ("is_local_test" to "true")) }
        assertThrows(IllegalArgumentException::class.java) { EventParser.parse(data - "expires_at") }
        assertThrows(IllegalArgumentException::class.java) { EventParser.parse(data + ("is_test" to "1")) }
        assertThrows(IllegalArgumentException::class.java) { EventParser.parse(data + ("rule_version" to "-1")) }
    }
}
