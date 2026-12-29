package com.stocksleep.app.network

import com.stocksleep.app.core.*
import org.json.JSONObject
import java.time.LocalDate

internal fun AlarmState.canInspect(event: AlarmEvent) =
    !event.isTest && !event.isLocalOnly && event.options?.action == null &&
        events.any { it.event == event && !it.dismissed && (it.audioStartedAt > 0 || it.playbackRequestedAt > 0) } &&
        events.any { !it.dismissed && !it.event.isTest && it.audioStartedAt > 0 }

internal data class Filing(val date: String, val form: String, val summary: String)
internal data class Filings(val status: String, val items: List<Filing>) {
    companion object {
        // Only render plain text. Untrusted URLs in the response never reach an Intent.
        fun parse(data: JSONObject, event: AlarmEvent): Filings {
            require(data.textOrNull("event_id") == event.eventId && data.textOrNull("symbol") == event.symbol)
            val status = requireNotNull(data.textOrNull("status"))
            require(status in setOf("ok", "no_match", "not_configured", "unavailable"))
            val raw = data.getJSONArray("items")
            require(raw.length() <= 30 && (status == "ok" || raw.length() == 0))
            val rows = List(raw.length()) { index ->
                val item = raw.getJSONObject(index)
                fun field(key: String, max: Int) = requireNotNull(item.textOrNull(key)).also {
                    require(it.isNotBlank() && it.length <= max && it.none(Char::isISOControl))
                }
                Filing(LocalDate.parse(field("date", 10)).toString(), field("form", 32), field("summary", 400))
            }
            return Filings(status, rows)
        }
    }
}
