package com.stocksleep.app.network

import com.stocksleep.app.core.*
import com.stocksleep.app.data.SnapshotCodec
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class WatchPlanTest {
    private val open = 1_790_953_200_000L
    private val minute = 60_000L
    private val end = open + 180 * minute
    private val clock = WatchClock(open - 2 * minute, 9_000_000, 4)
    private val a = AlarmRule("watch-a", "AAPL", "100", enabled = true, activationId = "activation-1")
    private val b = a.copy(id = "second", activationId = "activation-2", symbol = "QQQ")
    private val state = AlarmState(rules = listOf(a))
    private fun plan(s: AlarmState = state) =
        WatchPlan("night", "generation", open, end, 15, clock).reconcile(s, clock.wall)
    private fun pulse(at: Long = open + minute, keys: String = a.watchKey()) = mapOf(
        "kind" to "watchdog", "session_id" to "night", "watch_id" to "generation", "rules" to keys,
        "checked_at" to "$at", "valid_until" to "${minOf(at + 75_000L, end)}")

    @Test fun pairedLiveResponseIsBoundToThisSessionAndTheKnownSchedule() {
        val request = watchRequest("night", "generation", true).getJSONObject("night")
        assertEquals("watchdog", request.getString("op"))
        assertFalse(watchRequest("night", "generation", false).getJSONObject("night").getBoolean("enabled"))
        val reply = JSONObject().put("session_id", "night").put("watch_id", "generation").put("enabled", true)
            .put("starts_at", open).put("ends_at", end).put("checked_at", clock.wall)
        val armed = WatchPlan.begin(reply, "night", "generation", 15, end, clock)
        assertEquals(open, armed.start)
        fun fails() = assertThrows(IllegalArgumentException::class.java) {
            WatchPlan.begin(reply, "night", "generation", 15, end, clock)
        }
        reply.put("ends_at", end + 1)
        fails()
        reply.put("ends_at", end).put("watch_id", "old")
        fails()
        reply.put("watch_id", "generation").put("checked_at", clock.wall - 75_001)
        fails()
    }

    @Test fun noFirstSignalAndNoNetworkStillExpiresOnlyDuringRegularSession() {
        assertEquals("34f43a622031a1f2ae8da5983c7195c9", a.watchKey())
        val p = plan()
        assertEquals(open + 15 * minute, p.dueAt)
        assertNull(p.expire(open - 1))
        assertNull(p.expire(open + 15 * minute - 1))
        assertNotNull(p.expire(open + 15 * minute))
        assertNull(p.expire(end))
        assertNull(p.reconcile(state, end).dueAt)
    }

    @Test fun transportDelayConsumesTheLeaseAndStaleOrWrongProofCannotExtendIt() {
        val time = open + minute
        val p = plan().renew(pulse(time), time + 55_000)
        assertEquals(time + 15 * minute, p.dueAt)
        assertNull(p.expire(open + 15 * minute))
        assertEquals(p, p.renew(pulse(time), time + 70_000))
        assertEquals(p, p.renew(pulse(time - 1), time + 70_000))
        val new = pulse(time + minute)
        for (bad in listOf(new + ("session_id" to "other"), new + ("watch_id" to "old"),
            new + ("rules" to b.watchKey()), new + ("kind" to "price"),
            new + ("valid_until" to "$end"), new + ("checked_at" to "bad"))) {
            assertEquals(p, p.renew(bad, time + minute))
        }
        assertEquals(p, p.renew(new, time))
        assertEquals(p, p.renew(new, time + minute + 75_000))
        val due = requireNotNull(p.dueAt)
        assertEquals(p, p.renew(pulse(due), due))
        assertNotNull(p.expire(due))
    }

    @Test fun newProofAfterIncidentRearmsWithoutDismissingItOrRepeatingAnOldIncident() {
        val p = plan()
        val due = requireNotNull(p.dueAt)
        val (warned, event) = p.expire(due)!!
        assertEquals(event, WatchPlan.read(p.json()).expire(due)!!.second)
        assertNull(warned.dueAt)
        assertNull(warned.expire(due + minute))
        assertEquals(warned, warned.renew(pulse(due), due + 1))
        val recovered = WatchPlan.read(warned.json()).renew(pulse(due + minute), due + minute)
        val later = recovered.expire(due + 16 * minute)!!
        assertNotEquals(event.eventId, later.second.eventId)
        assertFalse(event.alertDetails().contains("USD"))
        assertTrue(event.alertTitle().contains("확인할 수 없어요"))
        val ringing = state.copy(events = listOf(StoredEvent(event, receivedAt = due)))
        assertEquals(ringing, SnapshotCodec.decode(SnapshotCodec.encode(ringing)))
        assertFalse(ringing.canInspect(event))
        val played = AlarmStateMachine.recordPlayback(ringing, due)
        val failed = AlarmStateMachine.recordFailure(played, "fixture")
        val dismissed = AlarmStateMachine.dismissAll(failed) { error("must not rotate price activation") }
        assertEquals(state.rules, dismissed.rules)
        assertTrue(dismissed.pendingAcks.isEmpty())
        assertTrue(dismissed.ringing.isEmpty())
        assertFalse(AlarmStateMachine.accept(state, event, due).accepted)
    }

    @Test fun twoDistinctRulesMayRecoverIndependentlyAndPartialProofDoesNotHideFailure() {
        val two = state.copy(rules = listOf(a, b))
        val p = plan(two).renew(pulse(), open + minute)
        assertEquals(open + 15 * minute, p.dueAt)
        val (warned, _) = p.expire(open + 15 * minute)!!
        assertEquals(open + 16 * minute, warned.dueAt)
        assertEquals(open + 15 * minute, warned.targets.getValue(b.watchKey()).warned)
        val secondChunk = p.renew(pulse(keys = b.watchKey()), open + minute + 1)
        assertEquals(open + 16 * minute, secondChunk.dueAt)
        assertNull(secondChunk.expire(open + 15 * minute))
    }

    @Test fun offDeletionAndReactivationInvalidateOldConfirmations() {
        val p = plan().renew(pulse(), open + minute)
        for (r in listOf(a.copy(enabled = false), a.copy(deleted = true),
            a.copy(options = RuleOptions(action = "record")), a.copy(options = RuleOptions(action = "notify")))) {
            assertNull(p.reconcile(AlarmState(rules = listOf(r)), open + 2 * minute).dueAt)
        }
        val other = a.copy(version = 2, activationId = "other")
        val revised = p.reconcile(AlarmState(rules = listOf(other)), open + 2 * minute)
        assertEquals(open + 17 * minute, revised.dueAt)
        assertEquals(revised, revised.renew(pulse(open + 3 * minute), open + 3 * minute))
        val future = a.copy(options = RuleOptions(startAt = open + 100 * minute, endAt = open + 130 * minute))
        val limited = plan(AlarmState(rules = listOf(future)))
        assertEquals(open + 115 * minute, limited.dueAt)
        assertNull(limited.expire(open + 130 * minute))
        assertNull(plan(AlarmState(rules = listOf(a.copy(options =
            RuleOptions(startAt = open, endAt = open + 15 * minute))))).dueAt)
    }

    @Test fun serverConsumptionAloneDoesNotSilenceAFailedDelivery() {
        val consumed = state.copy(rules = listOf(a.copy(serverTriggered = true)))
        val p = plan().reconcile(consumed, open)
        assertNotNull(p.dueAt)
        val price = AlarmEvent("price", a.id, 1, a.activationId, a.symbol, "100", "99", "lte",
            open, open, open + 300_000)
        val received = consumed.copy(events = listOf(StoredEvent(price, receivedAt = open)))
        assertNotNull(p.reconcile(received, open).dueAt)
        assertNull(p.reconcile(AlarmStateMachine.recordPlayback(received, open), open).dueAt)
        val incident = requireNotNull(p.expire(open + 15 * minute)).second
        val both = received.copy(events = received.events + StoredEvent(incident, receivedAt = incident.detectedAt))
        val durable = SnapshotCodec.decode(SnapshotCodec.encode(both))
        assertEquals(listOf(price, incident), durable.ringing)
        val dismissed = AlarmStateMachine.dismissAll(durable) { "new-id" }
        assertFalse(dismissed.rules.single().enabled)
        assertEquals(listOf("price"), dismissed.pendingAcks.map { it.eventId })
    }

    @Test fun sameBootClockChangesDoNotMoveTheDeadlineAndRebootRestoresTheOriginalInstant() {
        val p = plan()
        val jumped = clock.copy(wall = end + minute, elapsed = clock.elapsed + 3 * minute)
        assertEquals(open + minute, p.rebase(jumped).now(jumped))
        val reboot = WatchClock(open + 16 * minute, 1500, clock.boot + 1)
        val persisted = WatchPlan.read(p.json()).rebase(reboot)
        assertEquals(p.dueAt, persisted.dueAt)
        assertNotNull(persisted.expire(persisted.now(reboot)))
    }
}
