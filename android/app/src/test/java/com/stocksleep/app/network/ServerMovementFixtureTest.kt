package com.stocksleep.app.network

import com.stocksleep.app.core.*
import com.stocksleep.app.data.SnapshotCodec
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

/**
 * Frozen PC/server outputs, 2026-12-23 UTC. Both used synthetic prices. The Android side
 * exercises the production wire codec, parser, reducer and snapshot, without Firebase or a device.
 */
class ServerMovementFixtureTest {
    private fun fixture(file: String) = JSONObject(
        requireNotNull(javaClass.getResourceAsStream("/movement/$file")).bufferedReader().use { it.readText() }
    )

    private fun parse(data: JSONObject): AlarmEvent {
        val fields = data.keys().asSequence().associateWith { data.get(it) as String }
        return EventParser.parse(fields)
    }

    private fun saved(id: String, payload: JSONObject): AlarmState {
        val ids = listOf(id, payload.getString("activation_id")).iterator()
        val (state, rule) = AlarmStateMachine.save(AlarmState(), null, payload.getString("symbol"), null,
            payload.getString("direction"), "sound", false, payload.getInt("window_minutes"),
            payload.getString("change_percent")) { ids.next() }
        val outgoing = JSONObject(ruleBody(rule).toString())
        assertEquals(payload.keys().asSequence().associateWith { payload.get(it) },
            outgoing.keys().asSequence().associateWith { outgoing.get(it) })
        return state
    }

    @Test fun syntheticKisFrameThroughMockAdminSdkMatchesLiveFormatAndDismissal() {
        // JSON portion of artifacts/pc-resume-20261223T192258Z/delivery-193257408/pytest.log.
        val source = fixture("kis-mock-sdk.json")
        assertEquals("synthetic_kis_to_mock_sdk", source.getString("fixture"))
        val state = saved("rise-1", source.getJSONObject("rule"))
        val event = parse(source.getJSONObject("data"))
        assertFalse(event.isTest || event.isLocalTest)
        assertEquals("100.0000", event.referencePrice)
        assertEquals("103.0000", event.triggerPrice)
        assertEquals("3.00", event.changePercent)
        assertEquals(300_000L, event.expiresAt - event.detectedAt)
        assertEquals(1_000L, event.marketEventTime - requireNotNull(event.referenceMarketEventTime))
        assertFalse(AlarmStateMachine.accept(state, event, event.expiresAt).accepted)
        val received = AlarmStateMachine.accept(state, event, event.expiresAt - 1)
        assertTrue(received.accepted)
        val restored = SnapshotCodec.decode(SnapshotCodec.encode(received.state))
        assertTrue(AlarmStateMachine.canResumeKnownEvent(restored, event))
        assertEquals("AAPL 급등", restored.ringing.single().alertTitle())
        val stopped = AlarmStateMachine.dismissAll(restored) { "off" }
        assertTrue(stopped.pendingAcks.contains(PendingAck(event.eventId, source.getString("ack"))))
        assertFalse(AlarmStateMachine.canResumeKnownEvent(stopped, event))
        assertFalse(stopped.rules.single().enabled)
    }

    @Test fun fastApiTestClientAndSqliteFixtureMatchesPutReceiptAndRemoteTest() {
        // Exact copy of server/build/movement-20261223/http-fcm-fixture.json.
        val source = fixture("http-fcm-fixture.json")
        val state = saved(source.getString("route").substringAfterLast('/'), source.getJSONObject("put_request"))
        val rule = state.rules.single()
        val receipt = ruleReceipt(rule, source.getJSONObject("put_response"))
        assertFalse(receipt.monitoring || receipt.instrumentValidated || receipt.triggered)
        assertEquals(0, source.getJSONArray("test_quotes").getJSONObject(0).getJSONObject("response").getJSONArray("events").length())
        val event = parse(source.getJSONObject("fcm_data"))
        assertTrue(event.isTest && !event.isLocalTest)
        assertEquals("100.00", event.referencePrice)
        assertEquals("102.5000", event.triggerPrice)
        assertEquals(60_000L, event.expiresAt - event.detectedAt)
        val synced = AlarmStateMachine.markSynced(state, rule.id, rule.version, rule.activationId, receipt.monitoring,
            receipt.registeredAt, receipt.registeredAt)
        val received = AlarmStateMachine.accept(synced, event, event.expiresAt - 1)
        assertTrue(received.accepted)
        assertEquals("REMOTE TEST · AAPL 급등", received.state.ringing.single().alertTitle())
        assertFalse(AlarmStateMachine.accept(synced, event, event.expiresAt).accepted)
    }
}
