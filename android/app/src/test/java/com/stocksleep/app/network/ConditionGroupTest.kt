package com.stocksleep.app.network

import com.stocksleep.app.core.*
import com.stocksleep.app.data.SnapshotCodec
import com.stocksleep.app.ui.*
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

// Compare wire types and ordered rows without relying on JSONObject.similar (absent in Android).
internal fun orderedValues(value: Any): Any = when (value) {
    is JSONObject -> value.keys().asSequence().associateWith { orderedValues(value.get(it)) }
    is JSONArray -> List(value.length()) { orderedValues(value.get(it)) }
    is Int -> value.toLong()
    else -> value
}

/** Real Store, morning report and replay results exported from synthetic ticks. No FCM service or hardware. */
class ConditionGroupTest {
    private val wire = JSONObject(requireNotNull(javaClass.getResourceAsStream("/group-v6-wire.json"))
        .bufferedReader().use { it.readText() })
    private fun sample(i: Int) = wire.getJSONArray("cases").getJSONObject(i)
    private fun data(i: Int) = sample(i).getJSONObject("data").let { obj ->
        obj.keys().asSequence().associateWith { obj.get(it) as String }
    }
    private fun make(action: String = "ring") = AlarmDraft(symbol = "AAPL", mode = "fall", minutes = "1", percent = "1",
        sound = "local-tone", advanced = AdvancedDraft(action = action)).addCondition()
        .addCondition().updateRow(2, ConditionDraft("target", "gte", "101"))
    private fun rule(i: Int): AlarmRule {
        val draft = if (i == 0) make() else make("notify").moveEarlier(1)
            .updateRow(2, ConditionDraft("target", "lte", "99")).moveEarlier(2)
        val ids = listOf("fixture-group-${i + 1}", "sample-${i + 1}").iterator()
        val (s, rule) = draft.plan(1).apply(AlarmState()) { ids.next() }
        assertEquals(1, s.rules.size)
        assertEquals(orderedValues(sample(i).getJSONObject("request")), orderedValues(ruleBody(rule)))
        return rule
    }
    private fun invalid(block: () -> Unit) { assertTrue(runCatching(block).isFailure) }

    @Test fun addOppositeDefaultsAndEditRemoveMoveWithOneSharedAction() {
        val draft = make()
        assertEquals(listOf("fall", "rise", "target"), draft.rows.map { it.mode })
        assertEquals("1", draft.additional.first().minutes)
        assertEquals("1", draft.additional.first().percent)
        val changed = draft.updateRow(1, ConditionDraft("rise", minutes = "9", percent = "1.25"))
        assertEquals("1", changed.minutes)
        val saved = changed.plan(1).apply(AlarmState()).second
        assertEquals(9, saved.conditions[1].windowMinutes)
        assertEquals("1.25", saved.conditions[1].changePercent)
        val edit = AlarmDraft.edit(saved)
        assertEquals(saved.conditions, edit.plan(1).rows)
        assertEquals("local-tone", edit.sound)
        assertEquals("rise", edit.removeRow(0).mode)
        val single = edit.removeRow(0).removeRow(0)
        assertFalse(single.grouped)
        val remaining = single.plan(1).apply(AlarmState(rules = listOf(saved))).second
        assertEquals("gte", remaining.direction)
        assertFalse(ruleBody(remaining).has("conditions"))
        assertEquals(saved.id, remaining.id)
        assertNotEquals(saved.activationId, remaining.activationId)
        invalid { edit.plan(1).apply(AlarmState(rules = listOf(remaining))) }
        val bad = changed.updateRow(1, ConditionDraft("fall", minutes = "0", percent = "100"))
        assertEquals(2, bad.errors(true).otherRow)
        invalid { bad.plan(1) }
        var growing = draft
        repeat(5) { growing = growing.addCondition() }
        assertEquals(8, growing.rows.size)
        invalid { growing.addCondition() }
    }

    @Test fun stagePairsStayIndependentAndAdvancedSettingsAreNeverSilentlyDropped() {
        for (settings in listOf(AdvancedDraft(anchor = "activation"), AdvancedDraft(staged = true, firstPercent = "0.5"),
            AdvancedDraft(volume = "2"), AdvancedDraft(hold = "4"), AdvancedDraft(startAt = 1, endAt = 20))) {
            invalid { make().copy(advanced = settings).plan(2) }
        }
        val two = AlarmDraft(symbol = "AAPL", mode = "rise", percent = "5",
            advanced = AdvancedDraft(staged = true, firstPercent = "2")).plan(1).apply(AlarmState()).first
        assertEquals(2, two.rules.size)
        assertTrue(two.rules.all { !it.grouped && !AlarmDraft.edit(it).groupAllowed })
        val together = make().plan(1).apply(two).first
        val restored = SnapshotCodec.decode(SnapshotCodec.encode(together))
        assertEquals(two.rules, restored.rules.take(2))
        assertEquals(3, restored.rules.size)
        invalid { AlarmDraft.edit(two.rules.first()).addCondition() }
        invalid { make().copy(id = two.rules.first().id, expectedVersion = 1).plan(1).apply(two) }
    }

    @Test fun signedOffEditAndTombstoneKeepTheWholeOrderedSetAndOldPushStaysInvalid() {
        val original = rule(0)
        val event = EventParser.parse(data(0))
        val off = AlarmStateMachine.setEnabled(AlarmState(rules = listOf(original)), original.id, false, "off")
        val (edited, revised) = AlarmDraft.edit(off.rules.single()).moveEarlier(1).plan(1).apply(off)
        assertFalse(revised.enabled)
        assertEquals(3, revised.conditions.size)
        val armed = AlarmStateMachine.setEnabled(edited, revised.id, true, "again")
        assertFalse(AlarmStateMachine.accept(armed, event, event.detectedAt).accepted)
        val deleted = AlarmStateMachine.delete(armed, revised.id, "deleted")
        val tombstone = SnapshotCodec.decode(SnapshotCodec.encode(deleted)).rules.single()
        assertTrue(tombstone.deleted && !tombstone.enabled)
        assertEquals(revised.conditions, tombstone.conditions)
        assertEquals(5L, tombstone.version)
    }

    @Test fun realStoreReceiptAndWakeupAreBoundToOneWinningEventAcrossRestarts() {
        val original = rule(0)
        val receipt = ruleReceipt(original, sample(0).getJSONObject("receipt"))
        val hit = ruleReceipt(original, sample(0).getJSONObject("consumed"))
        val event = EventParser.parse(data(0))
        assertEquals(event.eventId, hit.consumedEventId)
        val known = original.copy(registeredAt = receipt.registeredAt, serverTriggered = true, consumedEventId = hit.consumedEventId)
        val state = AlarmState(rules = listOf(known))
        assertFalse(AlarmStateMachine.accept(state, event.copy(eventId = "alien"), event.detectedAt).accepted)
        val received = AlarmStateMachine.accept(state, event, event.detectedAt)
        assertTrue(received.accepted)
        assertTrue(event.alertTitle().contains("조건 2번"))
        assertTrue(event.alertDetails().contains("최저가"))
        val stored = SnapshotCodec.encode(received.state)
        assertEquals(4, JSONObject(stored).getInt("schema"))
        val recovered = SnapshotCodec.decode(stored)
        assertEquals(listOf(event), recovered.ringing)
        assertTrue(AlarmStateMachine.canResumeKnownEvent(recovered, event))
        assertFalse(AlarmStateMachine.accept(recovered, event, event.detectedAt).accepted)
        val off = AlarmStateMachine.manualDismiss(recovered, event.detectedAt + 1000) { "dismiss" }
        assertFalse(off.rules.single().enabled)
        assertEquals(setOf("received", "dismissed"), off.pendingAcks.map { it.stage }.toSet())
        assertTrue(SnapshotCodec.decode(SnapshotCodec.encode(off)).ringing.isEmpty())
        for (bad in listOf(1, 3, null)) {
            val broken = JSONObject(stored)
            broken.getJSONArray("events").getJSONObject(0).getJSONObject("event").put("conditionIndex", bad)
            invalid { SnapshotCodec.decode(broken.toString()) }
        }
        invalid { SnapshotCodec.decode(JSONObject(stored).put("schema", 3).toString()) }
    }

    @Test fun notifyNeverRingsAndRearmingConsumedGroupStartsExactlyOneNewActivation() {
        val group = rule(1)
        val event = EventParser.parse(data(1))
        assertEquals("lte", event.direction)
        val state = AlarmState(rules = listOf(group))
        val accepted = AlarmStateMachine.accept(state, event, event.detectedAt)
        assertTrue(accepted.accepted)
        assertTrue(accepted.state.ringing.isEmpty())
        assertFalse(AlarmStateMachine.accept(accepted.state, event.copy(eventId = "other"), event.detectedAt).accepted)
        val consumed = group.copy(serverTriggered = true, consumedEventId = event.eventId)
        assertFalse(consumed.armed)
        val restored = SnapshotCodec.decode(SnapshotCodec.encode(accepted.state.copy(rules = listOf(consumed))))
        val again = AlarmStateMachine.setEnabled(restored, group.id, true, "second")
        assertTrue(again.rules.single().armed)
        assertNull(again.rules.single().consumedEventId)
        assertEquals(group.conditions, again.rules.single().conditions)
        assertFalse(AlarmStateMachine.accept(again, event, event.detectedAt).accepted)
        assertTrue(AlarmStateMachine.accept(again, event.copy(eventId = "later", activationId = "second", ruleVersion = 2),
            event.detectedAt).accepted)
        assertFalse(AlarmDraft.edit(consumed).plan(1).apply(restored).second.enabled)
    }

    @Test fun rejectsWrongRowOlderActivationAndEarlierPriorityContradictions() {
        val group = rule(0)
        val event = EventParser.parse(data(0))
        fun reject(e: AlarmEvent, r: AlarmRule = group) {
            assertFalse(AlarmStateMachine.accept(AlarmState(rules = listOf(r)), e, e.detectedAt).accepted)
        }
        for (value in listOf("", "0", "-1", "02", "1.0", "9", "9999999999999999999"))
            invalid { EventParser.parse(data(0) + ("condition_index" to value)) }
        invalid { EventParser.parse(data(0) + ("options" to """{"action":"record"}""")) }
        reject(event.copy(conditionIndex = null))
        reject(event.copy(conditionIndex = 1))
        reject(event.copy(conditionIndex = 8))
        reject(event.copy(triggerPrice = "100.99999999999999999999999999"))
        reject(event.copy(windowMinutes = 2))
        reject(event.copy(changePercent = "1.1"))
        reject(event.copy(options = RuleOptions(action = "notify")))
        reject(event.copy(ruleVersion = 2))
        reject(event.copy(referenceMarketEventTime = event.marketEventTime - 60_001))
        reject(event.copy(conditionIndex = 1), AlarmRule(group.id, group.symbol, null, "rise", enabled = true,
            activationId = group.activationId, windowMinutes = 1, changePercent = "1"))
        reject(event, group.copy(conditions = listOf(group.conditions.last(), group.conditions[1])))
        reject(event, group.copy(conditions = listOf(group.conditions[1].copy(changePercent = "0.9"), group.conditions[1])))
        val accepted = sample(0).getJSONObject("receipt")
        for (key in listOf("direction", "window_minutes", "change_percent")) {
            val changed = JSONObject(accepted.toString())
            changed.getJSONArray("conditions").getJSONObject(1).remove(key)
            invalid { ruleReceipt(group, changed) }
        }
        invalid { ruleReceipt(group, JSONObject(accepted.toString()).put("conditions", group.conditions.reversed().asRows())) }
        invalid { ruleReceipt(group, JSONObject(accepted.toString()).put("target_price", "101")) }
    }

    @Test fun recordReportAndTwentyDayPreviewConsumeTheServerGroupOnce() = runBlocking {
        assertEquals("PC가 기기 응답 확인", sendLabel("acknowledged"))
        assertEquals("상태 미확인", sendLabel("unknown"))
        val report = MorningReport.parse(wire.getJSONObject("report"))
        val summary = report.rules.single()
        assertEquals(3, summary.winner)
        assertEquals(3, report.events.single().winner)
        assertEquals("record", summary.action)
        assertEquals("recorded", report.events.single().state)
        assertEquals(3, summary.moves.size)
        val plan = AlarmDraft(symbol = "AAPL", mode = "rise", minutes = "1", percent = "1",
            advanced = AdvancedDraft(action = "record")).addCondition().addCondition()
            .updateRow(2, ConditionDraft("target", "gte", "101")).moveEarlier(2).plan(1)
        var calls = 0
        val result = runSimulation(plan) { request ->
            calls++
            val rule = request.getJSONObject("night").getJSONObject("rule")
            assertEquals("any", rule.getString("direction"))
            assertEquals(summary.rows, rule.getJSONArray("conditions").readRows(rule.readOptions()))
            wire.getJSONObject("simulation")
        }
        assertEquals(1, calls)
        assertEquals(3, result.single().days.single { it.triggered }.winner)
        assertTrue(result.single().alternatives.isEmpty())
    }
}
