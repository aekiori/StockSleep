package com.stocksleep.app.network

import com.stocksleep.app.core.*
import com.stocksleep.app.data.*
import org.json.JSONArray
import org.json.JSONObject

internal fun connectionHealthStatus(succeeded: Boolean, fcmConfigured: Boolean, fcmRegistered: Boolean, feedReady: Boolean, pcOnline: Boolean?, recordOnly: Boolean = false): String = when {
    pcOnline == false -> "Sites 연결됨 · PC 연결 필요"
    !succeeded -> "동기화 확인 필요"
    recordOnly && feedReady -> "기록 감시 연결됨 · 원격 발송 없음"
    !fcmConfigured -> "규칙 저장 가능 · 원격 수신 미설정"
    !fcmRegistered -> "FCM 기기 등록 확인 필요"
    !feedReady -> "서버 연결됨 · 시세 감시 준비 확인 필요"
    else -> "서버 응답 확인 · 감시 상태는 각 알람에 표시"
}


/** A list entry carries no is_test flag today. Bind it to the same account's live health response. */
internal data class SyncHealth(
    val checkedAt: Long, val online: Boolean?, val live: Boolean, val feed: Boolean, val delivery: Boolean,
    val registered: Boolean, val freshSymbols: Set<String>? = null
) {
    /** A heartbeat may veto an older positive rule receipt, never promote a negative one. */
    fun allows(row: AlarmRule): Boolean = freshSymbols?.let { symbols ->
        row.symbol in symbols && (row.options?.peerSymbol?.let { it in symbols } ?: true)
    } ?: true

    companion object {
        fun parse(body: JSONObject, now: Long, sites: Boolean): SyncHealth {
            val online = body.optJSONObject("relay")?.opt("pc_online") as? Boolean
            val checked = body.int64("checked_at") ?: 0
            val recent = checked > 0 && now - checked in -15_000L..60_000L
            val live = recent && body.opt("is_test") == false && online != false && (!sites || online == true)
            val provider = body.optJSONObject("provider")
            val feed = live && body.opt("monitoring") == true && provider?.opt("transport_ready") == true
            val delivery = body.optJSONObject("delivery")
            val fresh = if (provider != null && (provider.has("symbols") || provider.opt("kind") in setOf("kis", "alpaca"))) {
                // Recheck both quote age and heartbeat age. Sites may return a cached “fresh”
                // snapshot before the relay considers the PC disconnected.
                val rows = provider.optJSONObject("symbols")
                val limit = provider.int64("max_trade_age_seconds")?.takeIf { it in 1..Long.MAX_VALUE / 1000 }?.times(1000)
                val elapsed = (now - checked).coerceAtLeast(0)
                if (!feed || rows == null || limit == null || elapsed > limit) emptySet()
                else rows.keys().asSequence().filter { symbol ->
                    val item = rows.optJSONObject(symbol) ?: return@filter false
                    if (item.opt("state") != "fresh" || item.opt("subscribed") != true) return@filter false
                    val age = item.int64("eligible_trade_age_ms") ?: return@filter false
                    val market = item.int64("last_eligible_market_event_time") ?: return@filter false
                    val received = item.int64("last_eligible_received_at") ?: return@filter false
                    val allowed = 0L..(limit - elapsed)
                    age in allowed && market > 0 && checked - market in allowed &&
                        received > 0 && checked - received in allowed
                }.toSet()
            } else null
            // checkedAt is the phone's successful readback time, not the cached PC heartbeat time.
            return SyncHealth(if (recent) now else 0, online, live, feed,
                live && delivery?.opt("ready") == true, delivery?.opt("device_registered") == true, fresh)
        }
    }
}

internal fun recordOnlyAt(rows: List<AlarmRule>, now: Long): Boolean {
    val active = rows.filter { it.enabled && !it.deleted && !it.serverTriggered &&
        (it.options?.endAt ?: Long.MAX_VALUE) > now && (it.options?.startAt ?: 0) <= now }
    return active.isNotEmpty() && active.all { it.options?.action == "record" }
}

internal fun ruleIndex(array: JSONArray): Map<String, JSONObject> {
    return buildMap {
        for (i in 0 until array.length()) {
            val entry = array.getJSONObject(i)
            val id = entry.get("rule_id") as String
            check(id.isNotBlank() && put(id, entry) == null)
        }
    }
}

internal fun listReceipt(row: AlarmRule, result: JSONObject, health: SyncHealth?): RuleReceipt {
    check(!result.has("rule") && result.get("triggered") is Boolean && result.get("monitoring") is Boolean)
    return ruleReceipt(row, result, confirmedLiveList = health?.live == true)
}

internal fun RuleReceipt.change(row: AlarmRule, at: Long, health: SyncHealth?, remote: Boolean) =
    RuleChange(row, at, registeredAt, monitoring && health?.feed == true && health.allows(row) &&
        (row.options?.action == "record" || (remote && health.registered && health.delivery)),
        instrumentValidated, triggered, consumedEventId = consumedEventId)

private val ackRank = listOf("received", "playback_requested", "playback_failed", "suppressed", "dismissed")
internal fun validAck(ack: PendingAck, reply: JSONObject): Boolean {
    val requested = ackRank.indexOf(ack.stage)
    val effective = ackRank.indexOf(reply.opt("stage") as? String ?: return false)
    return requested >= 0 && effective >= requested && reply.opt("event_id") == ack.eventId &&
        reply.opt("applied") is Boolean && (reply.int64("recorded_at") ?: 0) > 0
}

/** The server stops resending after any ACK. Keep local reception durable while a handoff is outstanding.
 * A legacy ACK without a stored event is unchanged. Only a price notice can time out before posting.
 */
internal fun AlarmState.sendableAcks(settings: ConnectionSettings, now: Long): List<PendingAck> {
    if (pendingAcks.isEmpty()) return emptyList()
    val waiting = events.asSequence().filter { row ->
        if (row.event.options?.action == "notify") row.pendingNotice && now < row.event.expiresAt
        else !row.dismissed && row.playbackRequestedAt == 0L && row.audioStartedAt == 0L && row.lastFailure.isEmpty()
    }.map { it.event.eventId }.toHashSet()
    return pendingAcks.filter { ack -> ack.belongsTo(settings) && !ack.eventId.startsWith("watchdog-") &&
        (ack.stage != "received" || ack.eventId !in waiting) }
}

/** Recheck between HTTP calls so new receipts and stops cut ahead of subsequent rule work.
 * Only exact acknowledged rows are removed. Server ACK rank is monotone even for late playback history.
 */
internal class AckQueue(private val account: SyncAccount, private val store: SyncStore, private val now: () -> Long,
                        private val send: (PendingAck) -> JSONObject) {
    private val attempted = mutableSetOf<PendingAck>()
    val delivered = mutableSetOf<PendingAck>()
    var retry = false
        private set
    private var ready: Iterator<PendingAck> = emptyList<PendingAck>().iterator()
    private var lastList: List<PendingAck>? = null
    private var lastEvents: List<StoredEvent>? = null

    fun drain() {
        while (true) {
            val state = store.state
            if (state.pendingAcks !== lastList || state.events !== lastEvents) {
                lastList = state.pendingAcks
                lastEvents = state.events
                ready = state.sendableAcks(account.settings, now()).filter { it !in attempted }.distinct()
                    .sortedBy { when (it.stage) { "received" -> 0; "dismissed" -> 1; "playback_requested" -> 2; else -> 3 } }
                    .iterator()
            }
            if (!ready.hasNext()) return
            val ack = ready.next()
            check(store.current(account))
            attempted.add(ack)
            try {
                if (validAck(ack, send(ack))) delivered.add(ack) else retry = true
            } catch (e: ApiException) {
                // A missing old event must not permanently block new alarms. Keep for the next scheduled audit.
                if (e.code != 404) retry = true
                if (e.code in listOf(401, 403, 503, 504)) throw e
            } catch (e: java.io.IOException) { retry = true; throw e }
            catch (_: Exception) { retry = true }
        }
    }
}
