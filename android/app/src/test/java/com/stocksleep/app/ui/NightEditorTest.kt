package com.stocksleep.app.ui

import com.stocksleep.app.core.*
import com.stocksleep.app.data.SnapshotCodec
import com.stocksleep.app.network.*
import org.junit.Assert.*
import org.junit.Test

class NightEditorTest {
    private val now = 1_800_000_000_000L
    private val draft = AlarmDraft(symbol = "aapl", mode = "fall", percent = "5.00", sound = "content://test")
    private fun invalid(block: () -> Unit) { assertTrue(runCatching(block).isFailure) }

    @Test fun twoStagesAreAtomicLinkedLocallyAndIndependentlyArmed() {
        val options = AdvancedDraft(staged = true, firstPercent = "2", volume = "2", anchor = "activation")
        val plan = draft.copy(advanced = options).plan(now)
        val state = plan.apply(AlarmState()).first
        val (early, final) = state.rules
        assertTrue(early.enabled && final.enabled)
        assertEquals("notify", early.options!!.action)
        assertNull(final.options!!.action)
        assertEquals("2", early.changePercent)
        assertEquals("5.00", final.changePercent)
        assertNull(final.windowMinutes)
        assertEquals("activation", final.options.anchor)
        assertEquals("2", early.options.volumeMultiple)
        assertNotNull(early.stageGroup)
        assertEquals(early.stageGroup, final.stageGroup)
        assertNotEquals(early.id, final.id)
        assertNotEquals(early.activationId, final.activationId)
        assertFalse(ruleBody(early).has("stageGroup"))
        assertFalse(ruleBody(final).has("window_minutes"))
        assertEquals(state, SnapshotCodec.decode(SnapshotCodec.encode(state)))
        val after = AlarmStateMachine.setEnabled(state, early.id, false, "pause")
        assertTrue(after.rules.last().enabled)
        assertEquals(final, after.rules.last())
        val edit = AlarmDraft.edit(after.rules.first()).copy(percent = "3").plan(now)
        val (edited, saved) = edit.apply(after)
        assertFalse(saved.enabled)
        assertEquals(3L, saved.version)
        assertEquals(early.stageGroup, saved.stageGroup)
        assertEquals(2, edited.rules.size)
        invalid { edit.apply(edited) }
    }

    @Test fun invalidStagesAndIrrelevantFieldsCannotCreatePartialPair() {
        for (percent in listOf("0", "5", "5.0", "5.0001", "abc", "")) {
            invalid { draft.copy(advanced = AdvancedDraft(staged = true, firstPercent = percent)).plan(now) }
        }
        invalid { draft.copy(advanced = AdvancedDraft(staged = true, action = "record", firstPercent = "2")).plan(now) }
        val movement = draft.copy(minutes = "bad", advanced = AdvancedDraft(anchor = "activation", hold = "12"))
        assertTrue(movement.errors(true).valid)
        assertNull(movement.plan(now).condition.options!!.holdSeconds)
        val target = movement.copy(mode = "target", price = "50").plan(now)
        assertNull(target.condition.options!!.anchor)
        assertEquals(12, target.condition.options.holdSeconds)
    }

    @Test fun validPeerAndHoursRoundTripWhileExpiredOrInvalidDateCannotSave() {
        val options = AdvancedDraft(anchor = "open_gap", usePeer = true, peer = "qqq", peerPercent = "2",
            peerDirection = "fall", startAt = now, endAt = now+1, action = "notify")
        val saved = draft.copy(advanced = options).plan(now).apply(AlarmState()).second
        assertEquals("QQQ", saved.options!!.peerSymbol)
        assertEquals(saved.condition, AlarmDraft.edit(saved).condition())
        assertNull(saved.windowMinutes)
        assertTrue(saved.options.activeAt(now))
        assertFalse(saved.options.activeAt(now+1))
        invalid { AlarmDraft.edit(saved).plan(now+1) }
        invalid { draft.copy(advanced = options.copy(startAt = null)).plan(now) }
        invalid { draft.copy(advanced = options.copy(endAt = now)).plan(now) }
        invalid { draft.copy(advanced = options.copy(endAt = Long.MAX_VALUE)).plan(now) }
        invalid { draft.copy(advanced = options.copy(volume = "1")).plan(now) }
        invalid { draft.copy(advanced = options.copy(peer = "aapl")).plan(now) }
        invalid { draft.copy(advanced = options.copy(peerPercent = "100")).plan(now) }
        invalid { draft.copy(advanced = options.copy(peerPercent = "0.1e-2")).plan(now) }
    }

    @Test fun homeAndMonitorNeverCountScheduledExpiredOrConsumedRules() {
        val rule = draft.plan(now).apply(AlarmState()).second.copy(syncState = "synced", monitoring = true, lastSyncAt = now)
        val rows = listOf(rule.copy(options = RuleOptions(startAt = now+1, endAt = now+100)),
            rule.copy(options = RuleOptions(startAt = now-1, endAt = now)),
            rule.copy(options = RuleOptions(action = "record"), serverTriggered = true),
            rule.copy(options = RuleOptions(action = "notify"), serverTriggered = true))
        val state = homeState(rows, true, connectionHealthStatus(true,true,true,true,true), now, now)
        assertEquals(0, state.activeCount)
        assertEquals(listOf(RuleStatus.Scheduled, RuleStatus.Expired, RuleStatus.Recorded, RuleStatus.NoticeUnknown), state.items.map { it.status })
        assertTrue(activeSymbols(rows, now).isEmpty())
        assertEquals(setOf("AAPL"), activeSymbols(rows, now, true))
        val peer = rule.copy(options = RuleOptions(peerSymbol = "QQQ", peerDirection = "rise", peerPercent = "1"))
        assertEquals(setOf("QQQ", "AAPL"), activeSymbols(listOf(peer), now))
    }

    @Test fun recordOnlyHealthCannotAuthorizePushOrStaleMonitoring() {
        val rule = draft.plan(now).apply(AlarmState()).second.copy(syncState = "synced", monitoring = true, lastSyncAt = now)
        val rows = listOf(rule.copy(id = "record", options = RuleOptions(action = "record")), rule,
            rule.copy(id = "notify", options = RuleOptions(action = "notify")))
        val status = connectionHealthStatus(true, false, false, true, null, recordOnly = true)
        val state = homeState(rows, true, status, now, now)
        assertEquals(LinkState.Recording, state.link)
        assertEquals(1, state.activeCount)
        assertEquals(listOf(RuleStatus.Monitoring, RuleStatus.Disconnected, RuleStatus.Disconnected), state.items.map { it.status })
        assertEquals(0, homeState(rows, true, status, now, now + 120_001).activeCount)
        assertEquals(0, homeState(rows, true, connectionHealthStatus(true, false, false, true, false, recordOnly = true), now, now).activeCount)
    }

    @Test fun defaultDraftStaysOnOriginalSchemaAndUnchangedWire() {
        val state = draft.plan(now).apply(AlarmState()).first
        val rule = state.rules.single()
        assertNull(rule.options)
        assertFalse(ruleBody(rule).has("options"))
        assertEquals(2, org.json.JSONObject(SnapshotCodec.encode(state)).getInt("schema"))
        assertEquals(Page.Editor, Page.Simulation.parent())
        assertEquals(Page.Home, Page.Night.parent())
        assertEquals(Page.Home, Page.Morning.parent())
    }
}
