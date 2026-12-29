package com.stocksleep.app.network

import com.stocksleep.app.core.*
import com.stocksleep.app.ui.plot
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class NightClientTest {
    private val id = "5033fc55-e005-4e96-b358-8655f0221efe"
    private val now = 1_800_000_000_000L
    private val event = AlarmEvent("e", "r", 1, "a", "AAA", "101", "102", "gte", now, now+2, now+300002)
    private val simulation = """{"pending":false,"symbol":"AAA","requested_days":20,"observed_days":2,
        "complete_days":0,"triggered_days":1,"partial_days":2,"missing_days":18,"peak_hour_et":10,
        "days":[{"date":"2026-12-22","samples":2,"partial":true,"triggered":true,"first_at":1}],
        "alternatives":[{"change_percent":"4","triggered_days":0}]}"""
    private fun invalid(block: () -> Unit) { assertTrue(runCatching(block).isFailure) }

    @Test fun everyNightOperationUsesExclusiveEnvelopeWithNoRegistrationToken() {
        val ops = listOf("status", "start", "stop", "report", "context", "result", "filings", "simulate")
        for (op in ops) {
            val body = when (op) {
                "status", "report" -> nightBody(op)
                "simulate" -> nightBody(op, symbol = "AAA", condition = AlarmCondition("gte", "3.50", null, null))
                else -> nightBody(op, id)
            }
            assertEquals(setOf("night"), body.keys().asSequence().toSet())
            assertFalse(body.toString().contains("token"))
            val payload = body.getJSONObject("night")
            assertEquals(op, payload.getString("op"))
            if (op == "filings" || op == "context") {
                assertEquals(setOf("op", "event_id"), payload.keys().asSequence().toSet())
                assertEquals(id, payload.getString("event_id"))
            }
            if (op == "simulate") {
                assertEquals(20, payload.getInt("days"))
                assertEquals(setOf("symbol","direction","target_price"),payload.getJSONObject("rule").keys().asSequence().toSet())
            }
        }
        invalid { nightBody("register") }
        invalid { nightBody("start", null) }
    }

    @Test fun sessionAcknowledgementBindsIdAndExpiresWithoutNetwork() {
        val obj = JSONObject("""{"active":true,"session_id":"$id","started_at":1,"ends_at":100,"ended_at":null,
            "sleep_prevented":true,"sleep_status":"active","checked_at":2,"is_test":false}""")
        val session = Session.parse(obj, id)
        assertTrue(session.live(99))
        assertFalse(session.live(100))
        assertTrue(session.prevented)
        invalid { Session.parse(obj, "other") }
        invalid { Session.parse(JSONObject(obj.toString()).put("ended_at", 30), id) }
        invalid { Session.parse(JSONObject(obj.toString()).put("ends_at", "100"), id) }
        assertFalse(Session.parse(obj.put("active", false).put("session_id", JSONObject.NULL)).live(99))
    }

    @Test fun noNetworkNoTradeClosedMarketStaleHeartbeatAndUnrelatedSymbolAreNotFeedLoss() {
        val watch = setOf("AAA")
        val connected = NightHealth.parse(JSONObject("""{"provider":{"session":"regular_open","transport_ready":false,
            "symbols":{"AAA":{"state":"transport_disconnected","subscribed":false,"gap_since":420}}},
            "checked_at":$now,"is_test":false,"relay":{"pc_online":true},"delivery":{"ready":false}}"""))
        assertEquals(Outage.Feed, connected.outage(watch, now))
        assertEquals(Outage.Pc, connected.copy(pcOnline = false).outage(watch, now))
        assertEquals(420L, connected.symbols.single().gapAt)
        val unavailable: NightHealth? = null
        assertNull(unavailable.outage(watch, now))
        assertNull(connected.copy(session = "closed").outage(watch, now))
        assertNull(connected.copy(session = "unknown").outage(watch, now))
        assertNull(connected.copy(transport = true).outage(watch, now))
        assertNull(connected.copy(test = true).outage(watch, now))
        assertNull(connected.copy(pcOnline = null).outage(watch, now))
        assertNull(connected.copy(checked = now - 60_001).outage(watch, now))
        assertNull(connected.outage(setOf("OTHER"), now))
        assertNull(connected.copy(pcOnline = false).outage(emptySet(), now))
        listOf("no_recent_eligible_trade", "calendar_unknown", "subscription_pending", "market_closed").forEach { state ->
            assertNull(connected.copy(symbols = listOf(connected.symbols.single().copy(state = state))).outage(watch, now))
        }
    }

    @Test fun lossNeedsTwoObservationsAndRearmsOnlyAfterReset() {
        val first = LossState().observe(Outage.Pc, now)
        assertFalse(first.due)
        assertFalse(first.observe(Outage.Pc, now + 59999).due)
        val lasting = first.observe(Outage.Pc, now + 60000)
        assertTrue(lasting.due)
        assertFalse(lasting.copy(warned = true).observe(Outage.Pc, now + 600000).due)
        assertFalse(lasting.observe(null, now + 120000).observe(Outage.Pc, now + 240000).due)
        assertFalse(first.observe(Outage.Feed, now + 60000).due)
        assertFalse(first.observe(Outage.Pc, now - 1).due)
        assertFalse(first.observe(Outage.Pc, now + 91*60000).due)
    }

    @Test fun pendingSimulationUsesSameJobThenIteratesStageTwoWithoutRegistering() = runBlocking {
        var waits = 0
        val calls = mutableListOf<JSONObject>()
        val condition = AlarmCondition("rise", null, 5, "5")
        val answer = runSimulation(RulePlan("AAA", condition, "", false, firstPercent = "2"), wait = { waits++ }) {
            val request = it.getJSONObject("night")
            calls.add(request)
            if (request.getString("op") == "simulate") JSONObject("""{"pending":true,"job_id":"fixture"}""")
            else { assertEquals("fixture", request.getString("job_id")); JSONObject(simulation) }
        }
        assertEquals(2, waits)
        assertEquals(listOf("simulate", "result", "simulate", "result"), calls.map { it.getString("op") })
        assertEquals("notify", calls[0].getJSONObject("rule").getJSONObject("options").getString("action"))
        assertFalse(calls[2].getJSONObject("rule").has("options"))
        assertEquals(18L, answer.first().missing)
        assertEquals(1L, answer.last().triggered)
        assertTrue(answer.first().days.single().partial)
        assertEquals("4%", answer.first().alternatives.single().first)
    }

    @Test fun mismatchedSimulationDoesNotAppearUnderNewDraft() {
        invalid { Simulation.parse(JSONObject(simulation), "OTHER") }
        invalid { Simulation.parse(JSONObject(simulation).put("missing_days", 0), "AAA") }
        invalid { Simulation.parse(JSONObject(simulation).put("triggered_days", 3), "AAA") }
        invalid { Simulation.parse(JSONObject(simulation).put("pending", true), "AAA") }
    }

    @Test fun contextualPointsMustBelongToEventAndNeverComeFromFuture() {
        val data = JSONObject("""{"event_id":"e","symbol":"AAA","as_of":$now,"points":[[1,"100"],[$now,"102"]],
            "partial":true,"change_percent":null,"volume_multiple":"2.5",
            "peers":[{"symbol":"QQQ","change_percent":null,"as_of":$now}]}""")
        val context = PriceContext.parse(data, event)
        assertTrue(context.partial)
        assertNull(context.change)
        assertNull(context.peers.single().change)
        assertEquals("2.5", context.volume)
        invalid { PriceContext.parse(data, event.copy(eventId = "wrong")) }
        invalid { PriceContext.parse(data, event.copy(symbol = "OTHER")) }
        invalid { PriceContext.parse(data, event.copy(marketEventTime = now + 1)) }
        data.getJSONArray("points").getJSONArray(0).put(0, now + 1)
        invalid { PriceContext.parse(data, event) }
    }

    @Test fun chartTakesDecimalDifferencesBeforeConvertingAndHandlesFlatSeries() {
        val values = listOf("999999999999.000000000001", "999999999999.000000000002", "999999999999.000000000003")
        val series = plot(values.map { PricePoint(now, it) })
        assertEquals(listOf(0f, .5f, 1f), series.map { it.y })
        assertEquals(listOf(0f, .5f, 1f), series.map { it.x })
        assertEquals(.5f, plot(listOf(PricePoint(now,"3"))).single().y)
        assertTrue(plot(emptyList()).isEmpty())
    }

    @Test fun liveAudioGateExcludesTestDismissedNotifyUnstartedAndOtherEvents() {
        val playing = StoredEvent(event, receivedAt = now, audioStartedAt = now+1)
        fun allowed(row: StoredEvent) = AlarmState(events = listOf(row)).canInspect(row.event)
        assertTrue(allowed(playing))
        assertFalse(allowed(playing.copy(dismissed = true)))
        assertFalse(allowed(playing.copy(audioStartedAt = 0, playbackRequestedAt = now)))
        assertFalse(allowed(playing.copy(event = event.copy(isTest = true))))
        assertFalse(allowed(playing.copy(event = event.copy(isLocalTest = true))))
        assertFalse(allowed(playing.copy(event = event.copy(options = RuleOptions(action = "notify")))))
        assertFalse(AlarmState(events = listOf(playing)).canInspect(event.copy(eventId = "other")))
    }

    @Test fun filingsMatchLiveEventAndReturnOnlyPlainBoundedText() {
        val obj = JSONObject("""{"event_id":"e","symbol":"AAA","status":"ok","items":[
            {"date":"2026-12-04","form":"8-K","summary":"주요 경영사항 · 실적 발표","url":"https://example.invalid/"}]}""")
        val parsed = Filings.parse(obj, event)
        assertEquals("8-K", parsed.items.single().form)
        assertFalse(parsed.toString().contains("https"))
        invalid { Filings.parse(obj, event.copy(eventId = "other")) }
        invalid { Filings.parse(obj, event.copy(symbol = "OTHER")) }
        invalid { Filings.parse(obj.put("status", "unavailable"), event) }
        obj.put("items", org.json.JSONArray())
        for (status in listOf("not_configured", "no_match", "unavailable")) {
            assertEquals(status, Filings.parse(obj.put("status", status), event).status)
        }
        invalid { Filings.parse(obj.put("status", "unknown"), event) }
    }

    @Test fun timelineSeparatesPhoneClockFromServerAcknowledgementsAndOldRecords() {
        val data = JSONObject("""{"session_id":"$id","active":true,"started_at":1,"ended_at":null,"is_test":false,
            "gap_ms":1,"gap_count":1,"market_ms":4000,"elapsed_ms":9000,"truncated":true,
            "rules":[{"symbol":"AAA","direction":"gte","target_price":"101","action":"ring","samples":1,
            "partial":true,"triggered":true,"low":"102","high":"102","max_move_percent":null}],
            "events":[{"event_id":"e","rule_id":"r","symbol":"AAA","action":"ring","trigger_price":"102.0",
            "delivery_status":"dismissed","market_event_time":$now,"detected_at":${now+2},"received_at":${now+200},
            "dismissed_at":${now+600}}],"gaps":[{"symbol":"AAA","started_at":3,"ended_at":null,"reason":"gap"}]}""")
        val report = MorningReport.parse(data)
        assertTrue(report.active && report.truncated && report.rules.single().partial)
        assertNull(report.gaps.single().to)
        val row = report.events.single()
        val local = StoredEvent(event, dismissed = true, receivedAt = now - 40, audioStartedAt = now+10, dismissedAt = now+100)
        assertEquals(now-40, row.phoneReceipt(listOf(local), false)?.receivedAt)
        assertEquals(now+100, row.phoneReceipt(listOf(local), false)?.dismissedAt)
        assertEquals(now+600, row.dismissed)
        assertNull(row.phoneReceipt(listOf(local.copy(dismissedAt = null)), false)?.dismissedAt)
        assertNull(row.phoneReceipt(emptyList(), false))
        assertNull(row.phoneReceipt(listOf(local.copy(event = event.copy(eventId = "other"))), false))
        assertNull(row.phoneReceipt(listOf(local), true))
    }
}
