package com.stocksleep.app.network

import com.stocksleep.app.core.*
import com.stocksleep.app.data.*
import com.stocksleep.app.ui.*
import kotlinx.coroutines.*
import org.json.*
import org.junit.Assert.*
import org.junit.Test
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

// Identical inputs to the isolated v4 harness. No device, live transport, real token or file.
// Production pump, synchronization policy, batch merge, state owner, JSON encoding and wire codecs.
private val settings = ConnectionSettings("https://sim.invalid", "device", "synthetic")
private val now = 1_800_000_000_000L
private fun seed(size: Int, change: Boolean) = AlarmState(rules = (1..size).map {
    AlarmRule("r$it","AAPL","111.50",enabled=it==1,version=1,activationId="a$it",syncState="synced",
        lastSyncAt=now-1000,registeredAt=now-5000,monitoring=it==1)
}.map { if (change && it.id=="r1") it.copy(version=2, activationId="b", targetPrice="115", syncState="pending",registeredAt=0,monitoring=false) else it },
pendingAcks = if (!change) emptyList() else listOf("playback_requested","playback_failed","received","dismissed")
    .map { PendingAck("prior",it,settings.serverUrl,settings.deviceId) })

private fun ack(stage: String, id: String = "prior") = PendingAck(id,stage,settings.serverUrl,settings.deviceId)
private class Rig(initial: AlarmState = seed(2,false)) : SyncTransport {
    var clock = now
    var pairing = settings
    var token = "demo"
    var failWrite = false
    var writes = 0
    val calls = mutableListOf<String>()
    val registrations = mutableListOf<String>()
    val batches = mutableListOf<List<String>>()
    var adaptBatch: (Int, JSONObject) -> Unit = { _, _ -> }
    val ledger = AlarmSnapshots({ initial }) { state ->
        if (failWrite) throw IOException("synthetic disk fault")
        val bytes = SnapshotCodec.encode(state)
        check(SnapshotCodec.decode(bytes) == state)
        writes++
    }
    val db = SyncStore(this,ledger,{ pairing },{ token })
    val engine = SyncEngine(db,this,true) { clock }
    val state get() = db.state
    fun save(s: AlarmState) = synchronized(this) { ledger.replace(s) }
    fun run(full: Boolean = true) = engine.run(full)
    fun clear() { calls.clear(); writes = 0; clock++ }
    var before: (String) -> Unit = {}
    var override: (String) -> String? = { null }
    var health = JSONObject("""{"monitoring":true,"is_test":false,"checked_at":$now,"provider":{"transport_ready":true},"delivery":{"ready":true,"device_registered":true}}""")
    val remote = initial.rules.associate { it.id to entry(it) }.toMutableMap()
    private fun entry(row: AlarmRule) = ruleBody(row).put("rule_id",row.id)
        .put("registered_at",row.registeredAt.takeIf { it > 0 } ?: clock)
        .put("triggered",row.serverTriggered).put("enabled", row.enabled && !row.serverTriggered)
        .put("monitoring",row.enabled && !row.serverTriggered)

    override fun request(settings: ConnectionSettings, method: String, path: String, body: JSONObject?): String {
        check(settings == pairing)
        val tag = when {
            method=="POST" -> body!!.getString("stage")
            body?.has("night") == true -> "batch"
            else -> path
        }
        calls.add(tag)
        before(tag)
        override(tag)?.let { return it }
        return when {
            method == "GET" && path == "/health" -> health.toString()
            method == "GET" && path == "/v1/rules" -> JSONArray(remote.values.toList()).toString()
            method == "POST" && path.startsWith("/v1/events/") -> JSONObject().put("event_id",path.split("/")[3])
                .put("stage",tag).put("recorded_at",clock).put("applied",true).toString()
            method == "PUT" && path == "/v1/devices/device" && tag=="batch" -> {
                check(body!!.length()==1)
                val op = body.getJSONObject("night")
                check(op.length()==2 && op.getString("op")=="rule_batch")
                val ids = op.getJSONArray("rule_ids").let { a -> List(a.length()) { a.get(it) as String } }
                check(ids.size in 1..32 && ids.distinct().size==ids.size)
                batches.add(ids)
                val reply = JSONObject().put("rules",JSONArray(ids.reversed().mapNotNull { remote[it] }))
                    .put("missing",JSONArray(ids.filter { it !in remote }))
                adaptBatch(batches.size,reply)
                reply.toString()
            }
            method == "PUT" && path == "/v1/devices/device" -> {
                val fcm = body!!.getString("fcm_token")
                registrations.add(fcm)
                JSONObject().put("device_id","device").put("registered",true).put("fcm_registered",fcm.isNotBlank()).toString()
            }
            method == "PUT" && path.startsWith("/v1/rules/") -> {
                val id = path.substringAfterLast("/")
                val previous = remote[id]
                val same = previous?.opt("activation_id") == body!!.getString("activation_id")
                val receipt = JSONObject(body.toString()).put("rule_id",id)
                    .put("registered_at", if(same) previous!!.getLong("registered_at") else clock)
                    .put("triggered",false).put("monitoring",body.getBoolean("enabled"))
                remote[id] = receipt
                JSONObject().put("rule",receipt).put("monitoring",receipt.getBoolean("enabled"))
                    .put("is_test",false).put("instrument_validated",true).toString()
            }
            else -> throw AssertionError("unexpected wire request")
        }
    }
}

class HandoffSyncTest {
    private val event = AlarmEvent("event","r1",1,"a1","AAPL","111.50","100","lte",now,now,now+300_000)
    private fun received(notify: Boolean = false): AlarmState {
        val options = if (notify) RuleOptions(action="notify") else null
        val row = seed(1,false).rules.single().copy(options=options)
        val decision = AlarmStateMachine.accept(AlarmState(rules=listOf(row)),event.copy(options=options),now)
        assertTrue(decision.accepted)
        val saved = decision.state.copy(rules=listOf(row.copy(serverTriggered=true,monitoring=false)),
            pendingAcks=listOf(ack("received","event")))
        return SnapshotCodec.decode(SnapshotCodec.encode(saved))
    }

    @Test fun coldPollingDoesNotEndRetryBeforeHandoffOrSpinWhileWaiting() {
        val saved = received()
        for (change in listOf<(AlarmState) -> AlarmState>(
            { AlarmStateMachine.recordPlayback(it,now+5) },
            { AlarmStateMachine.recordFailure(it,"focus") },
            { AlarmStateMachine.manualDismiss(it,now+5) { "off" } }
        )) {
            val r = Rig(saved)
            assertTrue(r.run())
            assertFalse("received" in r.calls)
            assertTrue(AlarmStateMachine.canResumeKnownEvent(r.state,event))
            r.clear()
            assertFalse(r.engine.pending())
            assertTrue(r.run(false))
            assertTrue(r.calls.isEmpty())
            r.ledger.replaceLocal(change(r.state),settings)
            assertTrue(r.engine.pending())
            assertTrue(r.run(false))
            assertEquals("received",r.calls.first())
            assertTrue(r.calls[1] in listOf("playback_requested","playback_failed","dismissed"))
            assertTrue(r.state.pendingAcks.isEmpty())
        }
    }

    @Test fun pendingOrBlockedNoticeIsRetriedOnlyForTheExactLiveActivation() {
        val saved = received(true)
        val row = saved.events.single()
        val notice = row.event
        fun status(state: AlarmState, at: Long = now) = homeState(state.rules,true,"",0,at,events=state.events).items.single().status
        assertEquals(NoticeState.Pending,saved.noticeFor(notice,now))
        assertNull(saved.noticeFor(notice.copy(triggerPrice="99"),now))
        assertEquals(RuleStatus.NoticePending,status(saved))
        assertTrue(saved.ringing.isEmpty())
        for ((outcome, expected) in listOf(NoticeState.Blocked to RuleStatus.NoticeBlocked,
            NoticeState.Posted to RuleStatus.Notified, null to RuleStatus.NoticeUnknown)) {
            val copy = saved.copy(events=listOf(row.copy(notice=outcome)))
            val restored = SnapshotCodec.decode(SnapshotCodec.encode(copy))
            assertEquals(expected,status(restored))
            if (outcome == NoticeState.Blocked) {
                assertEquals(outcome,restored.noticeFor(notice,now))
                assertTrue(restored.sendableAcks(settings,now).isEmpty())
                assertEquals(RuleStatus.NoticeExpired,status(restored,event.expiresAt))
                assertEquals(NoticeState.Expired,restored.noticeFor(notice,event.expiresAt))
                assertEquals(restored.pendingAcks,restored.sendableAcks(settings,event.expiresAt))
            } else {
                assertNull(restored.noticeFor(notice,now))
                assertEquals(restored.pendingAcks,restored.sendableAcks(settings,now))
            }
        }
        for (changed in listOf(AlarmStateMachine.setEnabled(saved,"r1",false,"off"),
            AlarmStateMachine.delete(saved,"r1","delete"),
            AlarmStateMachine.save(saved,"r1","AAPL","95","lte","",true).first,
            settings.copy(deviceId="next").stateForConnectionChange(settings,saved) { "new" })) {
            assertEquals(NoticeState.Cancelled,changed.events.single().notice)
            assertNull(changed.noticeFor(notice,now))
        }
    }

    @Test fun watchdogIsLocalDurableAndNeverConsumesAPriceRuleOrQueuesAPriceAck() {
        val local = event.copy(eventId="watchdog-16af3daf-1ed0-4fb1-8c6c-6a698eb00bb1",ruleId="__watchdog__",
            symbol="WATCHDOG",targetPrice="1",triggerPrice="1",activationId="session",isWatchdog=true)
        val original = seed(1,false)
        val persisted = original.copy(events=listOf(StoredEvent(local,receivedAt=now)))
        val bytes = SnapshotCodec.encode(persisted)
        assertEquals(5,JSONObject(bytes).getInt("schema"))
        val restored = SnapshotCodec.decode(bytes)
        assertEquals(listOf(local),restored.ringing)
        assertFalse(AlarmStateMachine.accept(original,local,now).accepted)
        assertFalse(AlarmStateMachine.canResumeKnownEvent(restored,local))
        val requested = AlarmStateMachine.recordPlayback(restored,now+1)
        val failed = AlarmStateMachine.recordFailure(requested,"playback")
        val stopped = AlarmStateMachine.manualDismiss(failed,now+2) { error("unexpected price rearm") }
        assertTrue(stopped.pendingAcks.isEmpty())
        assertEquals(original.rules,stopped.rules)
        assertEquals(now+2,stopped.events.single().dismissedAt)
        assertTrue(SnapshotCodec.decode(SnapshotCodec.encode(stopped)).ringing.isEmpty())
        assertTrue(runCatching { SnapshotCodec.decode(JSONObject(bytes).put("schema",4).toString()) }.isFailure)
    }

    @Test fun kisPerSymbolHealthVetoesStalePrimaryPeerAndExpiredRelayCacheWithoutPromotingNegativeList() {
        val row = seed(1,false).rules.single().copy(options=RuleOptions(peerSymbol="SPY",peerDirection="rise",peerPercent="1"))
        val r = Rig(AlarmState(rules=listOf(row)))
        fun symbol() = JSONObject().put("state","fresh").put("subscribed",true)
            .put("eligible_trade_age_ms",4999).put("last_eligible_market_event_time",now-4999).put("last_eligible_received_at",now-4999)
        val symbols = JSONObject().put("AAPL",symbol()).put("SPY",symbol()).put("MSFT",symbol())
        r.health.getJSONObject("provider").put("kind","kis").put("symbols",symbols).put("max_trade_age_seconds",5)
        fun expect(active: Boolean) {
            assertTrue(r.run())
            assertEquals(active,r.state.rules.single().monitoring)
        }
        expect(true)
        for (name in listOf("AAPL","SPY")) {
            symbols.getJSONObject(name).put("state","no_recent_eligible_trade")
            expect(false)
            symbols.remove(name)
            expect(false)
            symbols.put(name,symbol())
            expect(true)
        }
        r.health.getJSONObject("provider").put("kind","alpaca")
        symbols.getJSONObject("AAPL").put("subscribed",false)
        expect(false)
        symbols.put("AAPL",symbol())
        expect(true)
        r.health.put("relay",JSONObject().put("pc_online",true))
        r.clock += 2
        expect(false)
        r.clock = now
        r.remote.getValue(row.id).put("monitoring",false)
        expect(false)
    }

    @Test fun incrementalEditRevokesAnUnrelatedExpiredQuoteWithoutRefreshingItsConfirmation() {
        val r = Rig(seed(2,false))
        assertTrue(r.run())
        val confirmed = r.state.rules.first().lastSyncAt
        r.clear()
        r.save(AlarmStateMachine.setEnabled(r.state,"r2",true,"other"))
        r.health.getJSONObject("provider").put("kind","kis").put("max_trade_age_seconds",5)
            .put("symbols",JSONObject().put("AAPL",JSONObject().put("state","no_recent_eligible_trade")))
        assertTrue(r.run(false))
        assertFalse("/v1/rules" in r.calls)
        assertEquals(confirmed,r.state.rules.first().lastSyncAt)
        assertFalse(r.state.rules.first().monitoring)
    }
}

class GroupSyncTest {
    private fun one() = AlarmDraft(symbol = "AAPL", mode = "rise", minutes = "1", percent = "1")
        .addCondition().plan(now).apply(AlarmState()).first

    @Test fun oneRequestPerEditLostReplyRetriesOneIdentityWithoutSplittingTheRows() {
        val r = Rig(one())
        val rule = r.state.rules.single()
        val path = "/v1/rules/${rule.id}"
        r.override = { if (it == path) throw IOException("lost response") else null }
        assertFalse(r.run())
        assertFalse(r.state.rules.single().monitoring)
        assertEquals(listOf(path), r.calls.filter { it.startsWith("/v1/rules/") })
        r.clear()
        r.override = { null }
        assertTrue(r.run())
        assertEquals(listOf(path), r.calls.filter { it.startsWith("/v1/rules/") })
        val stored = r.remote.values.single()
        assertEquals(rule.activationId, stored.getString("activation_id"))
        assertEquals(2, stored.getJSONArray("conditions").length())
        assertTrue(r.state.rules.single().monitoring)
        r.clear()
        stored.getJSONArray("conditions").remove(1)
        assertFalse(r.run())
        assertFalse(r.state.rules.single().monitoring)
        assertEquals(2, r.state.rules.single().conditions.size)
        assertFalse(r.calls.contains(path))
    }

    @Test fun consumptionReadbackSurvivesReopenAndCannotTurnIntoAnAutomaticRearm() {
        val r = Rig(one())
        assertTrue(r.run())
        r.remote.values.single().put("triggered", true).put("enabled", false)
            .put("triggered_event_id", "winner").put("monitoring", false)
        r.clear()
        assertTrue(r.run())
        val persisted = SnapshotCodec.decode(SnapshotCodec.encode(r.state))
        assertEquals("winner", persisted.rules.single().consumedEventId)
        assertFalse(persisted.rules.single().armed)
        assertFalse(r.calls.any { it.startsWith("/v1/rules/") })
        r.remote.values.single().put("triggered_event_id", "other")
        assertFalse(r.run())
        assertEquals("winner", r.state.rules.single().consumedEventId)
    }
}

class SyncEngineTest {
    @Test fun matchedComparisonAndWorkerRecovery() {
        for (n in listOf(1,10,50)) for (edit in listOf(false,true)) {
            val rig = Rig(seed(n,edit))
            repeat(2) { pass ->
                assertTrue(rig.run(full = pass==0))
                println("v5 n=$n edit=$edit pass=$pass calls=${rig.calls.size} writes=${rig.writes} first_ack=${rig.calls.indexOf("received")+1} rule_puts=${rig.calls.count { it.startsWith("/v1/rules/") }}")
                if (pass == 0) {
                    assertEquals(1,rig.writes)
                    assertEquals(if (edit) 1 else 0,rig.calls.count { it.startsWith("/v1/rules/") })
                    assertEquals(if (!edit) 3 else if (n==1) 7 else 8,rig.calls.size)
                    if (edit) assertEquals(listOf("received","dismissed","playback_requested","playback_failed"),rig.calls.take(4))
                    assertTrue(rig.state.pendingAcks.isEmpty())
                    assertTrue(rig.state.rules.all { it.syncState=="synced" && it.lastSyncAt==now })
                } else {
                    assertEquals(0,rig.calls.size)
                    assertEquals(0,rig.writes)
                }
                rig.clear()
            }
        }
    }

    @Test fun onlyChangedRowsAreSentAndOtherTimestampsStayPut() {
        val r = Rig(seed(50,false))
        assertTrue(r.run())
        r.clear()
        r.save(AlarmStateMachine.setEnabled(r.state,"r2",true,"new"))
        r.clear()
        assertTrue(r.run(false))
        assertEquals(listOf("/v1/rules/r2","/health"),r.calls)
        assertEquals(now, r.state.rules.first().lastSyncAt)
        assertEquals(r.clock, r.state.rules[1].lastSyncAt)
        assertEquals(1,r.writes)
        r.clear()
        assertTrue(r.run())
        assertEquals(listOf("/v1/rules","/health"),r.calls)
        assertTrue(r.state.rules.all { it.lastSyncAt == r.clock })
    }

    @Test fun consumedRecordsAndServerTombstonesAreNeverRearmedOnReconcile() {
        val r = Rig()
        val row = r.remote.getValue("r1")
        row.put("triggered",true).put("enabled",false)
        assertTrue(r.run())
        assertTrue(r.state.rules.first().serverTriggered)
        assertFalse(r.state.rules.first().monitoring)
        r.clear()
        row.put("triggered",false).put("enabled",true)
        assertFalse(r.run())
        assertTrue(r.state.rules.first().serverTriggered)
        assertEquals("error",r.state.rules.first().syncState)
        r.remote.remove("r1")
        assertFalse(r.run())
        assertFalse(r.calls.any { it.startsWith("/v1/rules/") })
        assertTrue(r.state.rules.first().serverTriggered)
    }

    @Test fun deletedAndRearmedVersionsAndOldAckNeverCross() {
        val r = Rig()
        assertTrue(r.run())
        val prior = r.state.rules.first()
        val off = AlarmStateMachine.setEnabled(r.state,"r1",false,"off")
        val on = AlarmStateMachine.setEnabled(off,"r1",true,"fresh")
        val foreign = ack("dismissed").copy(deviceId="other")
        r.save(AlarmStateMachine.delete(on,"r2","dead").copy(pendingAcks=listOf(ack("dismissed"),foreign)))
        r.clear()
        assertTrue(r.run(false))
        assertEquals(listOf("dismissed","/v1/rules/r2","/v1/rules/r1","/health"),r.calls)
        assertEquals(prior.version+2, r.state.rules.first().version)
        assertTrue(r.state.rules.first().enabled)
        assertEquals("fresh",r.state.rules.first().activationId)
        assertTrue(r.state.rules.last().deleted)
        assertEquals(listOf(foreign),r.state.pendingAcks)
        assertTrue(r.run())
        assertEquals(1,r.calls.count { it=="dismissed" })
    }

    @Test fun absentOrMalformedAckIsRetainedAndLateTerminalReplyIsAccepted() {
        val late = ack("received")
        val old = ack("dismissed","absent")
        val bad = ack("suppressed","bad")
        val r = Rig(seed(1,false).copy(pendingAcks=listOf(old,bad,late)))
        r.override = { when(it) {
            "received" -> """{"event_id":"prior","stage":"dismissed","applied":false,"recorded_at":$now}"""
            "dismissed" -> throw ApiException(404)
            "suppressed" -> """{"event_id":"wrong","stage":"suppressed","applied":true,"recorded_at":$now}"""
            else -> null
        } }
        assertFalse(r.run())
        assertEquals(listOf(old,bad),r.state.pendingAcks)
        r.override = { if(it=="dismissed") throw ApiException(404) else null }
        assertTrue(r.run())
        assertEquals(listOf(old),r.state.pendingAcks)
        r.override = { null }
        assertTrue(r.run())
        assertTrue(r.state.pendingAcks.isEmpty())
    }

    @Test fun midFlightAcksPrecedeTheNextPendingPutWithoutLosingConcurrentEvidence() {
        val r = Rig(seed(4,false).let { s -> s.copy(rules=s.rules.map { it.copy(syncState="pending",registeredAt=0) }) })
        r.before = { if (it=="/v1/rules/r2") r.save(r.state.copy(pendingAcks=listOf(ack("dismissed"),ack("received")),
            diagnostic="concurrent",lastSoundConfirmedAt=now, scheduledTestAt=now+2000,scheduledTestId="saved")) }
        assertTrue(r.run())
        assertEquals(listOf("/v1/rules/r2","received","dismissed","/v1/rules/r3"),r.calls.drop(1).take(4))
        assertEquals("concurrent",r.state.diagnostic)
        assertEquals("saved",r.state.scheduledTestId)
        assertEquals(now,r.state.lastSoundConfirmedAt)
        assertTrue(r.state.pendingAcks.isEmpty())
    }

    @Test fun realPumpJoinsConcurrentWorkersAndDrainsNewActivation() = runBlocking {
        val r = Rig()
        val pump = SyncPump(this + Dispatchers.IO,r.engine)
        val entered = CountDownLatch(1)
        val resume = CountDownLatch(1)
        r.before = { if (it=="/v1/rules") { entered.countDown();check(resume.await(10,TimeUnit.SECONDS)) } }
        val pass = pump.request(true)
        assertTrue(entered.await(10,TimeUnit.SECONDS))
        repeat(20) { assertSame(pass,pump.request(it%2==0)) }
        r.save(AlarmStateMachine.setEnabled(r.state,"r1",false,"off"))
        assertSame(pass,pump.request(false))
        resume.countDown()
        assertTrue(withTimeout(10_000){pass.await()})
        assertEquals(1,r.calls.count {it=="/v1/rules"})
        assertEquals(1,r.calls.count {it=="/v1/rules/r1"})
        assertEquals(1,r.registrations.size)
        assertFalse(r.state.rules.first().enabled)
        assertFalse(r.state.rules.first().monitoring)
        assertEquals("synced",r.state.rules.first().syncState)
        assertEquals("off",r.state.rules.first().activationId)
        r.clear()
        assertTrue(pump.request(false).await())
        assertTrue(r.calls.isEmpty())
    }

    @Test fun oldAuthOrTokenEpochCannotApplyRepliesOrConsumeAcks() {
        val r = Rig(seed(1,true))
        val old = r.state
        r.before = { if (it=="received") {
            r.pairing = settings.copy(deviceId="different")
            r.db.credentialsChanged()
            r.pairing = settings
            r.db.credentialsChanged()
        } }
        assertFalse(r.run())
        assertEquals(listOf("received"),r.calls)
        assertEquals(old,r.state)
        assertEquals(0,r.writes)
        r.before = {}
        assertTrue(r.run())
        r.clear()
        r.before = { if (it=="/v1/rules") { r.token="fresh"; r.db.credentialsChanged() } }
        assertFalse(r.run())
        assertEquals(0,r.writes)
        r.before = {}
        assertTrue(r.run(false))
        assertEquals(listOf("demo","fresh"),r.registrations)
    }

    @Test fun outOfOrderFirebaseCallbacksAndUnchangedTokensDoNotRewriteSettings() {
        var saved = "cached"
        var count = 0
        val t = TokenUpdates({saved},{saved=it; count++})
        val stale = t.request()
        val recent = t.request()
        assertFalse(t.accept("older",stale))
        assertFalse(t.accept("cached",recent))
        val racing = t.request()
        assertTrue(t.accept("push"))
        assertFalse(t.accept("expired",racing))
        assertFalse(t.accept("push"))
        assertEquals("push", saved)
        assertEquals(1,count)
    }

    @Test fun serverErrorsAndResponseLossRetryOnlyTheUnconfirmedGeneration() {
        val r = Rig(seed(4,true))
        r.override = { if (it=="/v1/rules/r1") throw IOException("must not surface") else null }
        assertFalse(r.run())
        assertEquals("error",r.state.rules.first().syncState)
        assertTrue(r.state.rules.drop(1).all { it.syncState=="synced" && it.lastSyncAt==now-1000 })
        assertTrue(r.state.pendingAcks.isEmpty())
        assertEquals(1,r.writes)
        assertFalse(r.engine.status.value.contains("must not surface"))
        r.clear()
        r.override = { if(it=="/health") throw IOException() else null }
        assertFalse(r.run(false))
        assertFalse(r.state.rules.first().monitoring)
        assertEquals("synced",r.state.rules.first().syncState)
        assertEquals(0L,r.engine.checkedAt.value)
        r.clear()
        r.override = { null }
        assertTrue(r.run(false))
        assertEquals(listOf("/v1/rules","/health"),r.calls)
        assertTrue(r.state.rules.first().monitoring)
    }

    @Test fun storageFailureLeavesStateUnpublishedAndReceiptsRetryable() {
        val r = Rig(seed(2,true))
        val before = r.state
        r.failWrite = true
        assertFalse(r.run())
        assertEquals(before,r.state)
        assertEquals(0,r.writes)
        r.failWrite = false
        assertTrue(r.run(false))
        assertTrue(r.state.pendingAcks.isEmpty())
        assertEquals(1,r.writes)
        val blocked = AlarmSnapshots({ throw IOException() },{ fail("cannot replace unreadable state") })
        assertFalse(blocked.usable)
        assertTrue(runCatching { blocked.replace(AlarmState()) }.isFailure)
    }

    @Test fun contextMustBeCurrentLiveAndIndividuallyConfirmedForMonitoring() {
        val r = Rig()
        for (flag in listOf(true,"false",JSONObject.NULL)) {
            r.health.put("is_test",flag)
            assertTrue(r.run())
            assertFalse(r.state.rules.first().monitoring)
        }
        r.health.put("is_test",false).put("checked_at",now-60_001)
        assertFalse(r.run())
        assertEquals(0L,r.engine.checkedAt.value)
        r.health.put("checked_at",now)
        r.remote.getValue("r1").put("monitoring",false)
        assertTrue(r.run())
        assertFalse(r.state.rules.first().monitoring)
        r.remote.getValue("r1").put("monitoring",true)
        r.health.put("relay",JSONObject().put("pc_online",false))
        assertFalse(r.run())
        assertEquals(LinkState.NoPc,connectionState(true,r.engine.status.value,r.engine.checkedAt.value,now))
        assertFalse(r.state.rules.first().monitoring)
    }

    @Test fun expiredPushRuleDoesNotBlockVerifiedRecordOnlyMonitoring() {
        val rows = seed(2,false).rules
        val record = rows.first().copy(options=RuleOptions(action="record"))
        val expired = rows.last().copy(enabled=true,options=RuleOptions(startAt=now-100,endAt=now))
        val r = Rig(AlarmState(rules=listOf(record,expired)))
        r.token=""
        r.health.getJSONObject("delivery").put("ready",false).put("device_registered",false)
        assertTrue(r.run())
        val view = homeState(r.state.rules,true,r.engine.status.value,r.engine.checkedAt.value,now)
        assertEquals(LinkState.Recording,view.link)
        assertEquals(1,view.activeCount)
        assertEquals(RuleStatus.Expired,view.items.last().status)
        assertFalse(recordOnlyAt(listOf(record,expired.copy(options=null)),now))
    }

    @Test fun unknownOrAmbiguousReadbackFailsClosedWithoutWritingNewIntent() {
        val r = Rig()
        r.remote.getValue("r1").put("version",2)
        assertFalse(r.run())
        assertEquals("error",r.state.rules.first().syncState)
        assertEquals("synced",r.state.rules.last().syncState)
        r.clear()
        r.override = { if(it=="/v1/rules") JSONArray(listOf(r.remote.getValue("r1"),r.remote.getValue("r1"))).toString() else null }
        assertFalse(r.run())
        assertEquals(0,r.writes)
        assertFalse(r.calls.any {it.startsWith("/v1/rules/")})
    }

    @Test fun relayHeartbeatUsesLocalReadbackTimeAndRejectsStaleOrUnconfirmedPc() {
        val r = Rig()
        r.pairing = settings.copy(serverUrl="https://demo.chatgpt.site",sitesAccessToken="x".repeat(32))
        r.health.put("checked_at",now-5_000).put("relay",JSONObject().put("pc_online",true))
        assertTrue(r.run())
        assertEquals(now,r.engine.checkedAt.value)
        assertTrue(r.state.rules.first().monitoring)
        r.health.remove("relay")
        assertFalse(r.run())
        assertFalse(r.state.rules.first().monitoring)
        r.health.put("relay",JSONObject().put("pc_online",false))
        r.override = { if(it=="/v1/rules") throw ApiException(503) else null }
        assertFalse(r.run())
        assertEquals(LinkState.NoPc,connectionState(true,r.engine.status.value,r.engine.checkedAt.value,now))
        r.override = { null }
        r.health.getJSONObject("relay").put("pc_online",true)
        assertTrue(r.run(false))
        assertTrue(r.state.rules.first().monitoring)
    }

    @Test fun repairingMissingOrRolledBackOffIntentDoesNotRearmMissingActiveRules() {
        val rows = seed(3,false).rules
        val r = Rig(AlarmState(rules=listOf(rows.first(),rows[1].copy(deleted=true),rows.last().copy(version=2))))
        r.remote.remove("r1")
        r.remote.remove("r2")
        r.remote.getValue("r3").put("version",1).put("activation_id","old").put("enabled",true)
        assertFalse(r.run())
        assertEquals("error",r.state.rules.first().syncState)
        assertEquals(listOf("/v1/rules/r2","/v1/rules/r3"),r.calls.filter { it.startsWith("/v1/rules/") })
        assertTrue(r.remote.getValue("r2").getBoolean("deleted"))
        assertFalse(r.remote.getValue("r3").getBoolean("enabled"))
        assertTrue(r.state.rules.drop(1).all { it.syncState=="synced" })
        r.clear()
        assertFalse(r.run(false))
        assertFalse(r.calls.any { it.startsWith("/v1/rules/") })
    }

    @Test fun onlyNewAcksBindToCurrentPairingAndLocalNoOpSkipsSnapshot() {
        val old = PendingAck("unbound","dismissed")
        val existing = ack("received").copy(serverUrl="https://other.invalid")
        val r = Rig(seed(1,false).copy(pendingAcks=listOf(old,existing)))
        val state = r.state
        assertFalse(r.ledger.replaceLocal(state.copy(),settings))
        assertEquals(0,r.writes)
        val new = PendingAck("new","received")
        assertTrue(r.ledger.replaceLocal(state.copy(pendingAcks=listOf(old,existing,new,new)),settings))
        assertEquals(listOf(old,existing,ack("received","new")),r.state.pendingAcks)
        assertTrue(r.run())
        assertEquals(1,r.calls.count { it=="received" })
        assertEquals(listOf(old,existing),r.state.pendingAcks)
    }

    @Test fun eventArrivingDuringReadbackRetainsReceptionUntilPlaybackHandoff() {
        val r = Rig()
        val event = AlarmEvent("e","r1",1,"a1","AAPL","111.50","100","lte",now,now,now+300000)
        r.before = {
            if (it=="/v1/rules") {
                val accepted=AlarmStateMachine.accept(r.state,event,now)
                assertTrue(accepted.accepted)
                r.ledger.replaceLocal(accepted.state,settings)
            }
        }
        assertTrue(r.run())
        assertEquals(listOf("/v1/devices/device","/v1/rules","/health"),r.calls)
        assertEquals(listOf(event),r.state.ringing)
        assertTrue(r.state.rules.first().serverTriggered)
        assertFalse(r.state.rules.first().monitoring)
        assertEquals(listOf(ack("received","e")), r.state.pendingAcks)
        assertFalse(r.engine.pending())
        r.clear()
        r.ledger.replaceLocal(AlarmStateMachine.recordPlayback(r.state, now + 1), settings)
        assertTrue(r.run(false))
        assertEquals(listOf("received","playback_requested"), r.calls)
        assertTrue(r.state.pendingAcks.isEmpty())
    }

    @Test fun periodicOrColdReadbackAfterTtlDoesNotTreatOldRuleAsFreshFromHealthAlone() {
        val r = Rig()
        assertTrue(r.run())
        r.clear()
        r.clock = now+900_001
        r.health.put("checked_at",r.clock)
        assertTrue(r.run(false))
        assertEquals(listOf("/v1/devices/device","/v1/rules","/health"),r.calls)
        assertTrue(r.state.rules.all { it.lastSyncAt==r.clock })
        r.clear()
        r.override = { if(it=="/v1/rules") throw ApiException(502) else null }
        assertFalse(r.run())
        assertEquals(0L,r.engine.checkedAt.value)
        assertEquals(0,homeState(r.state.rules,true,r.engine.status.value,r.engine.checkedAt.value,r.clock).activeCount)
        assertFalse(r.calls.any { it.startsWith("/v1/rules/") })
    }

    @Test fun oldSuccessCannotMaskReactivationOrMixedStageFailure() {
        val advanced = AdvancedDraft(staged=true,firstPercent="2",anchor="activation")
        val plan = AlarmDraft(symbol="AAPL",mode="fall",percent="5",advanced=advanced).plan(now)
        val saved = plan.apply(AlarmState()).first
        val r = Rig(saved)
        val failed = "/v1/rules/"+saved.rules.last().id
        r.override = { if(it==failed) throw ApiException(422) else null }
        assertFalse(r.run())
        assertEquals(listOf("synced","error"),r.state.rules.map { it.syncState })
        assertEquals(1,r.writes)
        r.clear()
        r.override = { null }
        assertTrue(r.run(false))
        assertEquals(listOf(failed),r.calls.filter { it.startsWith("/v1/rules/") })
        assertTrue(r.state.rules.all { it.syncState=="synced" && it.stageGroup==saved.rules.first().stageGroup })
    }
}

/** Same production sync engine and isolated transport as above. Deliberately reverse server rows. */
class RuleBatchTest {
    private val sizeBody = """{"detail":"Core response too large"}"""
    private fun tooLarge() = httpFailure(502,"GET","/v1/rules") { sizeBody.byteInputStream() }
    private fun many(count: Int = 200) = seed(count,false).let { state ->
        state.copy(rules = state.rules.mapIndexed { i, rule -> rule.copy(
            id = java.util.UUID(0, i+1L).toString(), activationId = java.util.UUID(0, 300L+i).toString(),
            deleted = i != 0, soundUri = "content://fixture/$i"
        ) })
    }

    @Test fun twoHundredWith199TombstonesUseSevenBatchesOneWriteAndNoGetOrRulePut() {
        val original = many()
        val r = Rig(original)
        r.adaptBatch = { _,_ -> r.clock += 1000 }
        assertTrue(r.run())
        assertEquals(listOf(32,32,32,32,32,32,8),r.batches.map { it.size })
        assertEquals(original.rules.map { it.id },r.batches.flatten())
        assertEquals(listOf("/v1/devices/device")+List(7){"batch"}+"/health",r.calls)
        assertEquals(listOf("demo"),r.registrations)
        assertEquals(1,r.writes)
        assertEquals(199,r.state.rules.count { it.deleted })
        assertEquals(1,r.state.rules.count { it.monitoring })
        assertEquals(original.rules, r.state.rules.map { it.copy(lastSyncAt=now-1000) })
        assertEquals(now,r.state.rules.first().lastSyncAt)
        assertEquals(now+6000,r.state.rules.last().lastSyncAt)
        println("n=200 tombstones=199 batches=${r.batches.map { it.size }} allCalls=${r.calls.size} snapshotWrites=${r.writes}")
        r.clear()
        assertTrue(r.run(false))
        assertEquals(0,r.calls.size)
    }

    @Test fun realInProcessPcRelayResponseMatchesAndroidContract() {
        // Synthetic server fixture produced via RelayBridge.execute and ASGITransport, without sockets.
        val source = javaClass.getResourceAsStream("/rule-batch-wire.json")!!
        val fixture = JSONObject(source.bufferedReader().use { it.readText() })
        val rows = many(2).rules.map { it.copy(targetPrice="100",registeredAt=1790953200000L) }
        val ids = rows.map { it.id }+"unknown"
        var batches = 0
        val index = readRuleIndex(ids,{now},{},{
            throw httpFailure(502,"GET","/v1/rules"){
                fixture.getJSONObject("get_502").toString().byteInputStream()
            }
        }, { request ->
            batches++
            val op = request.getJSONObject("night")
            val expected = fixture.getJSONObject("request").getJSONObject("night")
            assertEquals(1,request.length())
            assertEquals(2,op.length())
            assertEquals(expected.getString("op"),op.getString("op"))
            assertEquals(expected.getJSONArray("rule_ids").toString(),op.getJSONArray("rule_ids").toString())
            fixture.getJSONObject("reply").toString()
        })
        assertEquals(1,batches)
        assertEquals(rows.map { it.id }.toSet(),index.keys)
        assertFalse(index.containsKey("unknown"))
        for (row in rows) {
            val parsed = listReceipt(row,index.getValue(row.id).body,null)
            assertEquals(row.registeredAt,parsed.registeredAt)
            assertFalse(parsed.monitoring)
        }
    }

    @Test fun thresholdUsesReadCountAndSmallGetCanFallBackForServerHistory() {
        for (count in listOf(64,65)) {
            val r = Rig(many(count))
            assertTrue(r.run())
            assertEquals(if (count==64) 1 else 0,r.calls.count { it=="/v1/rules" })
            assertEquals(if (count==64) emptyList<Int>() else listOf(32,32,1),r.batches.map { it.size })
        }
        val r = Rig(many(33))
        r.override = { if (it=="/v1/rules") throw tooLarge() else null }
        assertTrue(r.run())
        assertEquals(listOf("/v1/devices/device","/v1/rules","batch","batch","/health"),r.calls)
        assertEquals(listOf(32,1),r.batches.map { it.size })
        assertEquals(1,r.writes)
        assertEquals(listOf("demo"),r.registrations)
        println("n=33 largeServerHistory=502 fallback=${r.batches.map { it.size }} calls=${r.calls.size} writes=${r.writes}")
    }

    @Test fun onlySpecificErrorAtListEndpointAllowsFallbackAndBodyIsBounded() {
        assertTrue(tooLarge().ruleListTooLarge)
        assertTrue(httpFailure(502,"GET","/v1/rules") { """ { "detail" : "Core response too large" } """.byteInputStream() }.ruleListTooLarge)
        val huge = (sizeBody+" ".repeat(8192)).byteInputStream()
        assertFalse(httpFailure(502,"GET","/v1/rules") { huge }.ruleListTooLarge)
        assertTrue(huge.available()>7900)
        val errors = listOf(
            httpFailure(502,"PUT","/v1/devices/device") { throw AssertionError() },
            httpFailure(502,"GET","/health") { throw AssertionError() },
            httpFailure(401,"GET","/v1/rules") { throw AssertionError() },
            httpFailure(502,"GET","/v1/rules") { throw IOException() },
            httpFailure(502,"GET","/v1/rules") { null },
            httpFailure(502,"GET","/v1/rules") { """{"detail":"Core response too large","extra":1}""".byteInputStream() },
            httpFailure(502,"GET","/v1/rules") { """{"detail":"Bad Gateway"}""".byteInputStream() },
            httpFailure(502,"GET","/v1/rules") { "Core response too large".byteInputStream() })
        for (failure in errors) {
            assertFalse(failure.ruleListTooLarge)
            val r = Rig()
            r.override={ if(it=="/v1/rules") throw failure else null }
            assertFalse(r.run())
            assertEquals(0,r.batches.size)
            assertEquals(0,r.writes)
            assertEquals(0L,r.engine.checkedAt.value)
        }
    }

    @Test fun finalPageFailureDoesNotCommitEarlierPagesOrRepairEvenConfirmedEarlierMissingTombstone() {
        val original = many()
        val r = Rig(original)
        r.remote.remove(original.rules[2].id)
        r.override = { if (it=="batch" && r.batches.size==6) throw tooLarge() else null }
        assertFalse(r.run())
        assertEquals(7,r.calls.count {it=="batch"})
        assertFalse(r.calls.any { it.startsWith("/v1/rules") })
        assertEquals(original,r.state)
        assertEquals(0,r.writes)
        assertEquals(0L,r.engine.checkedAt.value)
        r.override={null}
        r.clear()
        assertTrue(r.run(false))
        assertEquals(7,r.calls.count {it=="batch"})
        assertEquals(1,r.calls.count {it.startsWith("/v1/rules/")})
        assertTrue(r.remote.getValue(original.rules[2].id).getBoolean("deleted"))
    }

    @Test fun rejectOmittedOverlappingDuplicateForeignOrMistypedRowsAndMissingIds() {
        val corruptions = listOf<(JSONObject)->Unit>(
            { it.remove("missing") },
            { it.put("rules",JSONArray()) },
            { val a=it.getJSONArray("rules");a.put(a.get(0)) },
            { val a=it.getJSONArray("rules");a.getJSONObject(0).put("rule_id","unrequested") },
            { it.getJSONArray("missing").put(it.getJSONArray("rules").getJSONObject(0).getString("rule_id")) },
            { it.put("rules",JSONArray()).put("missing",JSONArray(listOf("r65","r65"))) },
            { it.put("rules",JSONArray()).put("missing",JSONArray(listOf("r64"))) },
            { it.getJSONArray("missing").put(65) },
            { it.getJSONArray("rules").getJSONObject(0).put("rule_id",65) }
        )
        for ((n,damage) in corruptions.withIndex()) {
            val r=Rig(seed(65,false))
            val prior=r.state
            r.adaptBatch={ i,body -> if (i==3) damage(body) }
            assertFalse("case $n",r.run())
            assertEquals(3,r.batches.size)
            assertEquals(prior,r.state)
            assertFalse(r.calls.any { it.startsWith("/v1/rules") })
        }
        for (ids in listOf(emptyList(),listOf("a","a"),listOf("bad/one"),(1..33).map { "r$it" })) {
            assertTrue(runCatching { ruleBatchBody(ids) }.isFailure)
        }
    }

    @Test fun missingLegacyActiveIsNeverConvertedToAPutEvenAfterRetryAndReopen() {
        val old = many(65)
        val original = old.copy(rules = old.rules.map { it.copy(registeredAt=0) })
        val r=Rig(original)
        val id=original.rules.first().id
        r.remote.remove(id)
        assertFalse(r.run())
        assertEquals("readback_error",r.state.rules.first().syncState)
        assertTrue(r.state.rules.first().enabled)
        val reopened=Rig(SnapshotCodec.decode(SnapshotCodec.encode(r.state)))
        reopened.remote.remove(id)
        assertFalse(reopened.run(false))
        assertFalse((r.calls+reopened.calls).any { it.startsWith("/v1/rules/") })
    }

    @Test fun ackArrivalDuringReadCutsInBeforeFollowingPageAndSurvivesLaterFailure() {
        val r = Rig(many(65))
        val prior=r.state
        r.adaptBatch = { n,_ ->
            if (n==1) r.save(r.state.copy(pendingAcks=listOf(ack("dismissed"),ack("received"))))
            if (n==3) throw IOException("late page failure")
        }
        assertFalse(r.run())
        assertEquals(listOf("/v1/devices/device","batch","received","dismissed","batch","batch"),r.calls)
        assertTrue(r.state.pendingAcks.isEmpty())
        assertEquals(prior.rules,r.state.rules)
        assertEquals(0L,r.engine.checkedAt.value)
    }

    @Test fun accountAndRuleGenerationsBindAllReadbacks() {
        val original=many(65)
        val switched=Rig(original)
        switched.adaptBatch={ n,_ -> if(n==2) switched.db.credentialsChanged() }
        assertFalse(switched.run())
        assertEquals(2,switched.batches.size)
        assertEquals(original,switched.state)
        val edited=Rig(original)
        edited.adaptBatch={ n,_ -> if(n==2) edited.save(AlarmStateMachine.setEnabled(edited.state,original.rules.first().id,false,"off")) }
        assertTrue(edited.run())
        assertEquals("off",edited.state.rules.first().activationId)
        assertFalse(edited.state.rules.first().monitoring)
        assertEquals("pending",edited.state.rules.first().syncState)
        edited.clear()
        assertTrue(edited.run(false))
        assertEquals(listOf("/v1/rules/"+original.rules.first().id,"/health"),edited.calls)
    }
}
