package com.stocksleep.app.data

import android.content.Context
import android.util.AtomicFile
import com.stocksleep.app.core.*
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** One atomic, fsync-backed state replacement owns rules, dedup receipts, tombstones and ACKs. */
class SnapshotStore(context: Context) {
    private val file = AtomicFile(File(context.filesDir, "alarm-state.json"))
    fun read(): AlarmState {
        if (!file.baseFile.exists() && !File(file.baseFile.path + ".bak").exists()) return AlarmState()
        return SnapshotCodec.decode(file.openRead().use { it.readBytes().toString(Charsets.UTF_8) })
    }
    fun write(state: AlarmState) {
        val bytes = SnapshotCodec.encode(state).toByteArray(Charsets.UTF_8)
        val output = file.startWrite()
        try { output.write(bytes); file.finishWrite(output) }
        catch (failure: Throwable) { file.failWrite(output); throw failure }
    }
}

internal object SnapshotCodec {
    private fun JSONObject.optionalText(key: String) = if (has(key)) get(key) as String else null
    private fun JSONObject.optionalInt(key: String) = if (has(key)) get(key) as Int else null
    private fun JSONObject.optionalLong(key: String): Long? = if (!has(key)) null else when (val number = get(key)) {
        is Int -> number.toLong()
        is Long -> number
        else -> error("저장된 시각의 형식이 맞지 않아요.")
    }

    fun decode(raw: String): AlarmState {
        val json = JSONObject(raw)
        val schema = json.getInt("schema")
        require(schema in 1..5) { "지원하지 않는 로컬 저장 형식" }
        return AlarmState(
            rules = json.getJSONArray("rules").objects().map { rule -> AlarmRule(
                id = rule.getString("id"), symbol = rule.getString("symbol"), targetPrice = rule.optionalText("targetPrice"),
                direction = rule.getString("direction"), soundUri = rule.getString("soundUri"), enabled = rule.getBoolean("enabled"),
                version = rule.getLong("version"), activationId = rule.getString("activationId"), deleted = rule.getBoolean("deleted"),
                syncState = rule.getString("syncState"), lastError = rule.optString("lastError"),
                instrumentValidated = rule.optBoolean("instrumentValidated"), monitoring = rule.optBoolean("monitoring"), lastSyncAt = rule.optLong("lastSyncAt"),
                serverTriggered = rule.optBoolean("serverTriggered"), windowMinutes = rule.optionalInt("windowMinutes"),
                changePercent = rule.optionalText("changePercent"), registeredAt = rule.optionalLong("registeredAt") ?: 0,
                options = rule.readOptions(), stageGroup = rule.optionalText("stageGroup"),
                conditions = if (rule.has("conditions")) rule.getJSONArray("conditions").readRows(rule.readOptions()) else emptyList(),
                consumedEventId = rule.optionalText("consumedEventId")
            ).also { require(it.registeredAt >= 0 && (!it.primaryCondition.movement || schema >= 2))
                require(!it.grouped || schema >= 4)
                require(it.symbol != it.options?.peerSymbol && (schema >= 3 || (it.options == null && it.stageGroup == null))) } },
            events = json.getJSONArray("events").objects().map { row -> StoredEvent(
                event = decodeEvent(row.getJSONObject("event")), dismissed = row.getBoolean("dismissed"), receivedAt = row.getLong("receivedAt"),
                playbackRequestedAt = row.optLong("playbackRequestedAt"), audioStartedAt = row.optLong("audioStartedAt"), lastFailure = row.optString("lastFailure"),
                dismissedAt = row.optionalLong("dismissedAt"), notice = row.optionalText("notice")?.let(NoticeState::valueOf)) },
            pendingAcks = json.getJSONArray("acks").objects().map { PendingAck(it.getString("eventId"), it.getString("stage"), it.optString("serverUrl"), it.optString("deviceId")) },
            scheduledTestId = json.optString("scheduledTestId"), scheduledTestAt = json.optLong("scheduledTestAt"),
            scheduledTestSound = json.optString("scheduledTestSound"), lastSoundConfirmedAt = json.optLong("lastSoundConfirmedAt"), diagnostic = json.optString("diagnostic")
        ).also { state ->
            for (row in state.events) {
                val event = row.event
                if (event.isWatchdog) {
                    require(schema >= 5)
                    event.checkWatchdog()
                } else require(!event.reservedForWatchdog)
                if (row.notice != null) require(schema >= 5 && row.dismissed && event.options?.action == "notify")
                require(row.dismissedAt == null || (row.dismissed && row.dismissedAt > 0 && event.options?.action == null))
                if (event.options != null || event.evidence != null) require(schema >= 3)
                if (event.conditionIndex != null) require(schema >= 4 && event.conditionIndex in 1..MAX_CONDITIONS)
                if (event.condition.movement || event.options != null || event.evidence != null || event.conditionIndex != null ||
                    (!row.dismissed && state.rules.any { it.grouped && it.id == event.ruleId })) {
                    require(schema >= 2 && !event.isLocalTest)
                    require(event.options?.action == null || row.dismissed)
                    if (!row.dismissed) {
                        val rule = state.rules.single { it.id == event.ruleId }
                        // Recheck the original durable reception, never use the current clock as a stop timer.
                        val original = AlarmState(rules = listOf(rule))
                        require(AlarmStateMachine.accept(original, event, row.receivedAt).accepted)
                    } else require(event.matchesThreshold())
                } else require(event.referencePrice == null && event.referenceMarketEventTime == null)
            }
        }
    }
    fun encode(state: AlarmState): String {
        val grouped = state.rules.any { it.grouped } || state.events.any { it.event.conditionIndex != null }
        val movement = state.rules.any { it.primaryCondition.movement } || state.events.any { it.event.condition.movement }
        val extended = state.rules.any { it.options != null || it.stageGroup != null } || state.events.any { it.event.options != null }
        val handoff = state.events.any { it.notice != null || it.event.isWatchdog }
        return JSONObject().put("schema", if (handoff) 5 else if (grouped) 4 else if (extended) 3 else if (movement) 2 else 1).put("rules", JSONArray().apply { state.rules.forEach { rule -> put(JSONObject()
            .put("id", rule.id).put("symbol", rule.symbol).put("targetPrice", rule.targetPrice).put("direction", rule.direction)
            .apply { if (rule.grouped) put("conditions", rule.conditions.asRows()) }
            .put("consumedEventId", rule.consumedEventId)
            .put("options", rule.options?.json()).put("stageGroup", rule.stageGroup)
            .put("windowMinutes", rule.windowMinutes).put("changePercent", rule.changePercent)
            .apply { if (rule.registeredAt > 0) put("registeredAt", rule.registeredAt) }
            .put("soundUri", rule.soundUri).put("enabled", rule.enabled).put("version", rule.version).put("activationId", rule.activationId)
            .put("deleted", rule.deleted).put("syncState", rule.syncState).put("lastError", rule.lastError)
            .put("instrumentValidated", rule.instrumentValidated).put("monitoring", rule.monitoring).put("lastSyncAt", rule.lastSyncAt).put("serverTriggered", rule.serverTriggered)) } })
            .put("events", JSONArray().apply { state.events.forEach { row -> put(JSONObject().put("event", encodeEvent(row.event))
                .put("dismissed", row.dismissed).put("receivedAt", row.receivedAt).put("playbackRequestedAt", row.playbackRequestedAt)
                .put("audioStartedAt", row.audioStartedAt).put("lastFailure", row.lastFailure).put("dismissedAt", row.dismissedAt)
                .put("notice", row.notice?.name)) } })
            .put("acks", JSONArray().apply { state.pendingAcks.forEach { put(JSONObject().put("eventId", it.eventId).put("stage", it.stage).put("serverUrl", it.serverUrl).put("deviceId", it.deviceId)) } })
            .put("scheduledTestId", state.scheduledTestId).put("scheduledTestAt", state.scheduledTestAt)
            .put("scheduledTestSound", state.scheduledTestSound).put("lastSoundConfirmedAt", state.lastSoundConfirmedAt).put("diagnostic", state.diagnostic)
            .toString()
    }
    private fun JSONArray.objects() = (0 until length()).map { getJSONObject(it) }
    private fun encodeEvent(e: AlarmEvent) = JSONObject().put("eventId", e.eventId).put("ruleId", e.ruleId).put("ruleVersion", e.ruleVersion)
        .put("activationId", e.activationId).put("symbol", e.symbol).put("targetPrice", e.targetPrice).put("triggerPrice", e.triggerPrice)
        .put("direction", e.direction).put("marketEventTime", e.marketEventTime).put("detectedAt", e.detectedAt).put("expiresAt", e.expiresAt)
        .put("windowMinutes", e.windowMinutes).put("changePercent", e.changePercent)
        .put("referencePrice", e.referencePrice).put("referenceMarketEventTime", e.referenceMarketEventTime)
        .put("options", e.options?.json()).put("evidence", e.evidence?.json())
        .put("conditionIndex", e.conditionIndex)
        .put("isTest", e.isTest).put("currency", e.currency).put("isLocalTest", e.isLocalTest)
        .apply { if (e.isWatchdog) put("isWatchdog", true) }
    private fun decodeEvent(e: JSONObject) = AlarmEvent(e.getString("eventId"), e.getString("ruleId"), e.getLong("ruleVersion"),
        e.getString("activationId"), e.getString("symbol"), e.optionalText("targetPrice"), e.getString("triggerPrice"), e.getString("direction"),
        e.getLong("marketEventTime"), e.getLong("detectedAt"), e.getLong("expiresAt"), e.optBoolean("isTest"), e.optString("currency", "USD"), e.optBoolean("isLocalTest"),
        e.optionalInt("windowMinutes"), e.optionalText("changePercent"), e.optionalText("referencePrice"), e.optionalLong("referenceMarketEventTime"),
        e.readOptions(), e.readEvidence(), e.optionalInt("conditionIndex"), e.has("isWatchdog") && (e.get("isWatchdog") as Boolean))
}
