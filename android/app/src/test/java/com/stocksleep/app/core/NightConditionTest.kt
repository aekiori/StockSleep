package com.stocksleep.app.core

import com.stocksleep.app.data.SnapshotCodec
import com.stocksleep.app.network.*
import com.stocksleep.app.ui.RuleStatus
import com.stocksleep.app.ui.homeState
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.time.Instant

/** Synthetic quotes only. RuleWrite and fcm_data produced this fixture, not a feed, push sender or Android device. */
class NightConditionTest {
    private val cases = JSONArray(requireNotNull(javaClass.getResourceAsStream("/night-server-wire.json"))
        .bufferedReader().use { it.readText() })
    private val open = Instant.parse("2026-12-28T14:30:00Z").toEpochMilli()
    private fun row(name: String) = (0 until cases.length()).map { cases.getJSONObject(it) }.single { it.getString("name") == name }
    private fun raw(name: String) = row(name).getJSONObject("data").let { json ->
        json.keys().asSequence().associateWith { json.getString(it) }
    }
    private fun event(name: String) = EventParser.parse(raw(name))
    private fun rule(e: AlarmEvent) = AlarmRule(e.ruleId, e.symbol, e.targetPrice, e.direction,
        enabled = true, version = e.ruleVersion, activationId = e.activationId, changePercent = e.changePercent,
        windowMinutes = e.windowMinutes, options = e.options, registeredAt = open)
    private fun accept(e: AlarmEvent, r: AlarmRule = rule(e), now: Long = e.detectedAt) =
        AlarmStateMachine.accept(AlarmState(rules = listOf(r)), e, now)
    private fun invalid(block: () -> Unit) { assertTrue(runCatching(block).isFailure) }

    private fun shape(json: JSONObject): Map<String, Any> = json.keys().asSequence().associateWith { key ->
        when (val v = json.get(key)) {
            is JSONObject -> shape(v)
            is Int -> v.toLong()
            else -> v
        }
    }

    @Test fun actualStoreFixturesReceiptsAndPushPolicyMatchAndroid() {
        val cases = JSONObject(requireNotNull(javaClass.getResourceAsStream("/night-store-wire.json"))
            .bufferedReader().use { it.readText() }).getJSONArray("cases")
        assertEquals(5, cases.length())
        for (index in 0 until cases.length()) {
            val sample = cases.getJSONObject(index)
            val request = sample.getJSONObject("request")
            val receipt = sample.getJSONObject("rule")
            val rule = AlarmRule(receipt.getString("rule_id"), request.getString("symbol"), request.textOrNull("target_price"),
                request.getString("direction"), enabled = true, version = request.getLong("version"),
                activationId = request.getString("activation_id"), windowMinutes = request.int64("window_minutes")?.toInt(),
                changePercent = request.textOrNull("change_percent"), registeredAt = receipt.getLong("registered_at"),
                options = request.readOptions())
            assertEquals(shape(request), shape(ruleBody(rule)))
            assertEquals(rule.registeredAt, ruleReceipt(rule, receipt).registeredAt)
            if (rule.options?.action == "record") {
                assertTrue(sample.isNull("fcm_data"))
                continue
            }
            val fcm = sample.getJSONObject("fcm_data")
            val event = EventParser.parse(fcm.keys().asSequence().associateWith { fcm.getString(it) })
            val result = accept(event, rule)
            assertTrue("${rule.id} ${result.reason}", result.accepted)
            assertEquals(rule.options?.action == null, result.state.ringing.isNotEmpty())
            assertEquals(result.state, SnapshotCodec.decode(SnapshotCodec.encode(result.state)))
        }
    }

    @Test fun exactServerRequestReceiptFcmAndStorageRoundTrip() {
        for (name in listOf("open", "tracking", "held", "combined")) {
            val e = event(name)
            val r = rule(e)
            val sent = ruleBody(r)
            assertEquals(name, shape(row(name).getJSONObject("rule")), shape(sent))
            val accepted = JSONObject(sent.toString()).put("rule_id", e.ruleId).put("registered_at", open)
                .put("monitoring", true).put("is_test", false)
            assertTrue(ruleReceipt(r, accepted).monitoring)
            invalid { ruleReceipt(r, JSONObject(accepted.toString()).apply { remove("options") }) }
            invalid { ruleReceipt(r, JSONObject(accepted.toString()).apply { getJSONObject("options").put("unexpected", true) }) }
            if (e.options?.anchor != null) invalid { ruleReceipt(r, accepted.put("window_minutes", 5)) }
            val result = accept(e)
            assertTrue("$name ${result.reason}", result.accepted)
            val encoded = SnapshotCodec.encode(result.state)
            assertEquals(name, if (e.options?.action == "notify") 5 else 3, JSONObject(encoded).getInt("schema"))
            assertEquals(result.state, SnapshotCodec.decode(encoded))
        }
    }

    @Test fun oldNotificationWithoutPostEvidenceStaysUnknownEvenOnAnUnexpiredRedelivery() {
        val e = event("combined")
        assertEquals("notify", e.options?.action)
        val consumed = rule(e).copy(serverTriggered = true)
        val fresh = accept(e).state.copy(rules = listOf(consumed))
        val snapshot = JSONObject(SnapshotCodec.encode(fresh))
        assertEquals(5, snapshot.getInt("schema"))
        assertEquals(NoticeState.Pending, fresh.noticeFor(e, e.detectedAt))
        snapshot.put("schema", 3)
        invalid { SnapshotCodec.decode(snapshot.toString()) }
        // v3 recorded the receipt and excluded it from ringing, with no notification outcome.
        snapshot.getJSONArray("events").getJSONObject(0).remove("notice")
        val legacy = SnapshotCodec.decode(snapshot.toString())
        assertEquals(e, legacy.events.single().event)
        assertNull(legacy.events.single().notice)
        assertFalse(legacy.events.single().pendingNotice)
        val retry = AlarmStateMachine.accept(legacy, e, e.expiresAt - 1)
        assertFalse(retry.accepted)
        assertNull(retry.state.noticeFor(e, e.expiresAt - 1))
        assertTrue(retry.state.ringing.isEmpty())
        val home = homeState(legacy.rules, true, "", 0, e.detectedAt, events = legacy.events)
        assertEquals(RuleStatus.NoticeUnknown, home.items.single().status)
        assertEquals(legacy, SnapshotCodec.decode(SnapshotCodec.encode(legacy)))
    }

    @Test fun openComparesActualOpenWithScheduledPreviousCloseNotTrigger() {
        val e = event("open")
        assertEquals("99", e.triggerPrice)
        assertEquals("103", e.evidence!!.openPrice)
        assertEquals("100", e.referencePrice)
        assertEquals(5000L, e.marketEventTime - open)
        assertTrue(accept(e).accepted)
        assertFalse(accept(e.copy(triggerPrice = "999", evidence = e.evidence.copy(openPrice = "102.999999999999"))).accepted)
        assertFalse(accept(e.copy(marketEventTime = e.marketEventTime + 1)).accepted)
        assertFalse(accept(e.copy(referenceMarketEventTime = e.referenceMarketEventTime!! + 1)).accepted)
        assertFalse(accept(e.copy(evidence = e.evidence.copy(openAt = open + 1))).accepted)
        assertFalse(accept(e, rule(e).copy(registeredAt = open + 1)).accepted)
        assertFalse(accept(e.copy(options = e.options!!.copy(startAt = open + 1, endAt = open + 60000))).accepted)
        assertFalse(accept(e.copy(windowMinutes = 5)).accepted)
    }

    @Test fun exchangeUsesHolidayEarlyCloseDstAndUnknownYear() {
        fun at(s: String) = Instant.parse(s).toEpochMilli()
        assertTrue(ExchangeTime.validOpening(open, at("2026-12-24T18:00:00Z")))
        assertFalse(ExchangeTime.validOpening(open, at("2026-12-24T21:00:00Z")))
        assertTrue(ExchangeTime.validOpening(at("2026-03-09T13:30:00Z"), at("2026-03-06T21:00:00Z")))
        assertEquals(open, ExchangeTime.next(at("2026-12-25T14:30:00Z"))!!.first)
        assertNull(ExchangeTime.next(at("2030-01-01T00:00:00Z")))
    }

    @Test fun anchorRequiresSameSessionButNotRollingWindowAndRespectsRegistration() {
        val e = event("tracking")
        assertTrue(accept(e).accepted)
        assertFalse(accept(e.copy(referenceMarketEventTime = open - 86_400_000)).accepted)
        assertFalse(accept(e.copy(triggerPrice = "95.000000000001")).accepted)
        assertFalse(accept(e.copy(referenceMarketEventTime = open - 1)).accepted)
        assertFalse(accept(e.copy(changePercent = "4"), rule(e)).accepted)
        assertFalse(accept(e.copy(options = null, windowMinutes = 5)).accepted)
    }

    @Test fun targetHoldRequiresFullObservedTimeAndTarget() {
        val e = event("held")
        val evidence = e.evidence!!
        val held = evidence.holdStartedAt!!
        assertTrue(accept(e).accepted)
        assertFalse(accept(e.copy(evidence = evidence.copy(holdStartedAt = held + 1))).accepted)
        assertFalse(accept(e.copy(evidence = null)).accepted)
        assertFalse(accept(e.copy(triggerPrice = "99.999999999999")).accepted)
        assertFalse(accept(e, rule(e).copy(registeredAt = held + 1)).accepted)
        assertFalse(accept(e.copy(evidence = evidence.copy(volumeBefore = 100))).accepted)
    }

    @Test fun peerFreshnessReferenceAndExactVolumesAllMatter() {
        val e = event("combined")
        val p = e.evidence!!
        val at = e.marketEventTime
        assertTrue(accept(e).accepted)
        listOf(p.copy(peerAt = at - 5001), p.copy(peerAt = at + 1), p.copy(peerReferenceAt = at - 305001),
            p.copy(peerReferenceAt = at), p.copy(peerPrice = "98.000000000001"), p.copy(peerPrice = null),
            p.copy(volumeBefore = 0), p.copy(volumeNow = 99), p.copy(volumeNow = null),
            p.copy(volumeNow = 9_000_000_000_000_000_001L, volumeBefore = 4_500_000_000_000_000_001L)
        ).forEach { assertFalse(it.toString(), accept(e.copy(evidence = it)).accepted) }
        assertFalse(accept(e, rule(e).copy(registeredAt = open + 1)).accepted)
        assertFalse(accept(e.copy(options = e.options!!.copy(endAt = at))).accepted)
        assertFalse(accept(e.copy(options = e.options.copy(peerSymbol = "AAPL"))).accepted)
        assertFalse(accept(e.copy(options = e.options.copy(action = null)), rule(e)).accepted)
    }

    @Test fun exactTypedExtraJsonRejectsUnrelatedMissingDuplicateOrMalformedData() {
        val raw = raw("held")
        listOf("{}", "null", "{'hold_seconds':60}", """{"hold_seconds":"60"}""", """{"hold_seconds":60.0}""",
            """{"hold_seconds":60,"hold_seconds":60}""", """{"hold_seconds":60,"extra":0}""",
            """{"hold_seconds":4294967356}""", """{"hold_seconds":60,"action":null}""",
            """{"hold_seconds":60,"action":"ring"}""", """{"hold_seconds":60,"action":"record"}""").forEach { value ->
            invalid { EventParser.parse(raw + ("options" to value)) }
        }
        invalid { EventParser.parse(raw - "evidence") }
        invalid { EventParser.parse(raw - "options") }
        invalid { EventParser.parse(raw + ("evidence" to """{"hold_started_at":"42"}""")) }
        invalid { EventParser.parse(raw("open") + ("window_minutes" to "5")) }
        invalid { EventParser.parse(raw("tracking") - "options") }
        invalid { EventParser.parse(raw("combined") - "window_minutes") }
    }

    @Test fun notifyNeverJoinsExistingRingingPlayerOrRequestsPlaybackAndDeduplicates() {
        val e = event("combined")
        val active = event("held")
        val before = accept(active).state.copy(rules = listOf(rule(active), rule(e)))
        val after = AlarmStateMachine.accept(before, e, e.detectedAt)
        assertTrue(after.accepted)
        assertEquals(listOf(active), after.state.ringing)
        assertFalse(AlarmStateMachine.canResumeKnownEvent(after.state, e))
        assertFalse(AlarmStateMachine.accept(after.state, e, e.detectedAt).accepted)
        assertFalse(AlarmStateMachine.accept(after.state, e.copy(eventId = "other"), e.detectedAt).accepted)
        val playing = AlarmStateMachine.recordPlayback(after.state, e.detectedAt + 10)
        val stopped = AlarmStateMachine.manualDismiss(playing, e.detectedAt + 20) { "new" }
        assertEquals(listOf("received"), stopped.pendingAcks.filter { it.eventId == e.eventId }.map { it.stage })
        assertNull(stopped.events.single { it.event == e }.dismissedAt)
        assertEquals(0L, stopped.events.single { it.event == e }.playbackRequestedAt)
        assertFalse(accept(e, now = e.expiresAt).accepted)
        assertTrue(accept(e, now = e.expiresAt - 1).accepted)
    }

    @Test fun recordCanBeSavedButIsNeverAnAcceptedFcmOrAlarm() {
        val base = event("held")
        val e = base.copy(options = base.options!!.copy(action = "record"))
        assertFalse(accept(e).accepted)
        assertTrue(accept(e).state.ringing.isEmpty())
        val r = rule(e)
        assertEquals("record", ruleBody(r).getJSONObject("options").getString("action"))
        val state = AlarmState(rules = listOf(r))
        assertEquals(state, SnapshotCodec.decode(SnapshotCodec.encode(state)))
        invalid { SnapshotCodec.decode(JSONObject(SnapshotCodec.encode(accept(base).state)).apply {
            getJSONArray("events").getJSONObject(0).getJSONObject("event").getJSONObject("options").put("action", "record")
        }.toString()) }
    }

    @Test fun onlyExplicitManualDismissalPersistsTimeAndCannotBeRestamped() {
        val event = event("held")
        val state = accept(event).state
        val at = event.detectedAt + 1_000_000
        val saved = AlarmStateMachine.manualDismiss(state, at) { "off" }
        assertEquals(at, SnapshotCodec.decode(SnapshotCodec.encode(saved)).events.single().dismissedAt)
        assertEquals(at, AlarmStateMachine.manualDismiss(saved, at + 100) { "again" }.events.single().dismissedAt)
        assertNull(AlarmStateMachine.dismissAll(state) { "repair" }.events.single().dismissedAt)
        assertNull(AlarmStateMachine.setEnabled(state, event.ruleId, false, "off").events.single().dismissedAt)
        assertNull(AlarmStateMachine.delete(state, event.ruleId, "off").events.single().dismissedAt)
        val old = JSONObject(SnapshotCodec.encode(saved))
        old.getJSONArray("events").getJSONObject(0).remove("dismissedAt")
        assertNull(SnapshotCodec.decode(old.toString()).events.single().dismissedAt)
    }
}
