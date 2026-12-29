package com.stocksleep.app.data

import android.content.Context
import com.stocksleep.app.core.AlarmEvent
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream

/** Append-only, app-private observations. No auth token, FCM token, payload or exception is logged. */
class EvidenceJournal(context: Context) {
    private val file = File(context.filesDir, "alarm-observations.jsonl")
    @Synchronized fun append(stage: String, events: List<AlarmEvent>, detail: String = ""): Boolean = try {
        val row = JSONObject().put("observed_at", System.currentTimeMillis()).put("stage", stage).put("detail", detail)
            .put("events", JSONArray().apply { events.forEach { put(JSONObject().put("event_id", it.eventId)
                .put("rule_id", it.ruleId).put("rule_version", it.ruleVersion).put("activation_id", it.activationId)
                .put("local_test", it.isLocalTest).put("is_watchdog", it.isWatchdog).put("is_test", it.isTest)) } })
        FileOutputStream(file, true).use { it.write((row.toString() + "\n").toByteArray(Charsets.UTF_8)); it.fd.sync() }
        true
    } catch (_: Exception) { false }
}
