package com.stocksleep.app.network

import com.stocksleep.app.core.*
import org.json.JSONObject
import java.time.LocalDate
import java.util.UUID

internal fun checkedId(value: String?) = requireNotNull(value).also {
    require(Regex("[A-Za-z0-9_-]{1,128}").matches(it))
}

internal fun nightBody(op: String, id: String? = null, symbol: String? = null, condition: AlarmCondition? = null,
                       conditions: List<AlarmCondition> = emptyList()): JSONObject {
    val data = JSONObject().put("op", op)
    when (op) {
        "start" -> data.put("session_id", UUID.fromString(requireNotNull(id)).toString())
        "stop" -> data.put("session_id", checkedId(id))
        "status" -> require(id == null)
        "report" -> if (id != null) data.put("session_id", checkedId(id))
        "result" -> data.put("job_id", checkedId(id))
        "context", "filings" -> data.put("event_id", checkedId(id))
        "simulate" -> {
            val c = requireNotNull(condition)
            require(symbol != c.options?.peerSymbol)
            val rule = JSONObject().put("symbol", Validation.symbol(requireNotNull(symbol))).put("options", c.options?.json())
            if (conditions.isNotEmpty()) {
                validateRows(conditions, c.options)
                require(conditions.first() == c.copy(options = null))
                rule.put("direction", "any").put("conditions", conditions.asRows())
            } else rule.put("direction", c.direction).put("target_price", c.targetPrice)
                .put("window_minutes", c.windowMinutes).put("change_percent", c.changePercent)
            data.put("days", 20).put("rule", rule)
        }
        else -> error("unknown_op")
    }
    return JSONObject().put("night", data)
}

private fun JSONObject.maybeText(key: String) = if (isNull(key)) null else textOrNull(key)
private fun JSONObject.maybeNumber(key: String) = if (isNull(key)) null else int64(key)
private fun JSONObject.bool(key: String) = get(key) as Boolean
private fun JSONObject.num(key: String) = requireNotNull(int64(key)).also { require(it >= 0) }
private fun JSONObject.txt(key: String) = requireNotNull(textOrNull(key))
private fun JSONObject.ratio(key: String) = maybeText(key)?.also { require(it.length <= 160 && it.toBigDecimalOrNull() != null) }
private fun JSONObject.price(key: String) = maybeText(key)?.also { Validation.tradePrice(it) }
private fun JSONObject.rows(key: String) = getJSONArray(key).let { array -> List(array.length()) { array.getJSONObject(it) } }

internal data class Session(
    val id: String?, val active: Boolean, val start: Long?, val end: Long?, val ended: Long?,
    val test: Boolean, val prevented: Boolean, val sleep: String, val checked: Long, val journalError: Boolean
) {
    fun live(now: Long) = active && id != null && end != null && now < end
    companion object {
        fun parse(obj: JSONObject, expected: String? = null): Session = with(obj) {
            val id = maybeText("session_id")
            if (expected != null) require(id == expected)
            if (id != null) checkedId(id)
            val result = Session(id, bool("active"), maybeNumber("started_at"), maybeNumber("ends_at"),
                maybeNumber("ended_at"), bool("is_test"), bool("sleep_prevented"), txt("sleep_status"), num("checked_at"), opt("journal_error") == true)
            if (result.active) require(id != null && result.start != null && result.end != null &&
                result.start < result.end && result.ended == null)
            result
        }
    }
}

internal data class SymbolHealth(val symbol: String, val state: String, val subscribed: Boolean?, val lastAt: Long?, val gapAt: Long?, val openGap: String? = null)
internal data class NightHealth(
    val pcOnline: Boolean?, val session: String?, val transport: Boolean?, val delivery: Boolean?,
    val registered: Boolean?, val test: Boolean?, val checked: Long?, val symbols: List<SymbolHealth>
) {
    companion object {
        fun parse(obj: JSONObject): NightHealth {
            val p = obj.optJSONObject("provider")
            val delivery = obj.optJSONObject("delivery")
            val symbols = p?.optJSONObject("symbols")
            val rows = symbols?.keys()?.asSequence()?.sorted()?.map {
                val row = symbols.getJSONObject(it)
                SymbolHealth(it, row.txt("state"), row.opt("subscribed") as? Boolean,
                    row.maybeNumber("last_eligible_market_event_time"), row.maybeNumber("gap_since"), row.maybeText("open_gap_state"))
            }?.toList().orEmpty()
            return NightHealth(obj.optJSONObject("relay")?.opt("pc_online") as? Boolean,
                p?.maybeText("session"), p?.opt("transport_ready") as? Boolean, delivery?.opt("ready") as? Boolean,
                delivery?.opt("device_registered") as? Boolean, obj.opt("is_test") as? Boolean, obj.maybeNumber("checked_at"), rows)
        }
    }
}

private fun JSONObject.winner(count: Int = MAX_CONDITIONS) = if (has("condition_index"))
    (get("condition_index") as Int).also { require(it in 1..count) } else null
internal data class CheckDay(val date: String, val samples: Long, val partial: Boolean, val triggered: Boolean, val first: Long?,
                             val winner: Int? = null)
internal data class Simulation(
    val observed: Long, val complete: Long, val triggered: Long, val partial: Long, val missing: Long, val peakHour: Long?,
    val days: List<CheckDay>, val alternatives: List<Pair<String, Long>>, val test: Boolean
) {
    companion object {
        fun parse(obj: JSONObject, symbol: String, rowCount: Int = 0) = with(obj) {
            require(!bool("pending") && txt("symbol") == symbol && num("requested_days") == 20L)
            val days = rows("days").map { d ->
                CheckDay(LocalDate.parse(d.txt("date")).toString(), d.num("samples"), d.bool("partial"),
                    d.bool("triggered"), d.maybeNumber("first_at"), d.winner(rowCount)).also {
                    require((it.winner != null) == (it.triggered && rowCount > 0))
                }
            }
            val result = Simulation(num("observed_days"), num("complete_days"), num("triggered_days"), num("partial_days"),
                num("missing_days"), maybeNumber("peak_hour_et"), days, rows("alternatives").mapNotNull { a ->
                    val label = a.maybeText("change_percent")?.let { "$it%" } ?: a.maybeText("target_price")?.let { "$$it" }
                    label?.let { it to a.num("triggered_days") }
                }, opt("is_test") == true)
            require(result.observed + result.missing == 20L && result.triggered <= result.observed &&
                result.complete + result.partial == result.observed && days.size <= 20 &&
                result.peakHour?.let { it in 0..23 } != false)
            result
        }
    }
}

internal data class PricePoint(val at: Long, val price: String)
internal data class PeerMove(val symbol: String, val change: String?, val asOf: Long?)
internal data class PriceContext(
    val points: List<PricePoint>, val change: String?, val volume: String?, val partial: Boolean, val peers: List<PeerMove>
) {
    companion object {
        fun parse(obj: JSONObject, event: AlarmEvent): PriceContext = with(obj) {
            require(txt("event_id") == event.eventId && txt("symbol") == event.symbol && num("as_of") == event.marketEventTime)
            require(!has("is_test") || bool("is_test") == event.isTest)
            val array = getJSONArray("points")
            val points = List(array.length()) { index ->
                val pair = array.getJSONArray(index)
                require(pair.length() == 2)
                val at = pair.get(0)
                require(at is Long || at is Int)
                PricePoint((at as Number).toLong(), (pair.get(1) as String).also { Validation.tradePrice(it) })
            }
            require(points.all { it.at in 1..event.marketEventTime } && points.zipWithNext().all { it.first.at <= it.second.at })
            require(points.isEmpty() || (points.last().at == event.marketEventTime && points.last().price.toBigDecimal().compareTo(event.triggerPrice.toBigDecimal()) == 0))
            PriceContext(points, ratio("change_percent"), ratio("volume_multiple"), bool("partial"),
                rows("peers").map { peer ->
                    val at = peer.maybeNumber("as_of")
                    require(at == null || at in 1..event.marketEventTime)
                    PeerMove(peer.txt("symbol"), peer.ratio("change_percent"), at)
                })
        }
    }
}

internal data class RuleSummary(val symbol: String, val condition: AlarmCondition, val action: String, val low: String?,
    val high: String?, val maxMove: String?, val samples: Long, val partial: Boolean, val triggered: Boolean,
    val rows: List<AlarmCondition> = emptyList(), val moves: List<String?> = emptyList(), val winner: Int? = null)
internal data class DataGap(val symbol: String, val from: Long, val to: Long?, val reason: String)
internal data class Delivery(val eventId: String, val ruleId: String, val symbol: String, val action: String, val price: String, val state: String,
    val market: Long, val detected: Long, val accepted: Long?, val received: Long?, val requested: Long?,
    val failed: Long?, val dismissed: Long?, val suppressed: Long?, val retracted: Long?, val winner: Int? = null)
internal fun Delivery.phoneReceipt(rows: List<StoredEvent>, test: Boolean): StoredEvent? =
    rows.singleOrNull { row ->
        val event = row.event
        event.eventId == eventId && event.ruleId == ruleId && event.symbol == symbol && event.conditionIndex == winner &&
            event.isTest == test && !event.isLocalOnly && event.detectedAt == detected && event.marketEventTime == market &&
            (event.options?.action ?: "ring") == action && event.triggerPrice.toBigDecimal().compareTo(price.toBigDecimal()) == 0
    }

internal data class MorningReport(
    val id: String?, val active: Boolean, val start: Long?, val end: Long?, val elapsed: Long?, val gap: Long?,
    val gapCount: Long?, val truncated: Boolean, val test: Boolean, val rules: List<RuleSummary>,
    val gaps: List<DataGap>, val events: List<Delivery>, val journalError: Boolean = false, val marketMs: Long? = null
) {
    companion object {
        fun parse(obj: JSONObject): MorningReport = with(obj) {
            val id = maybeText("session_id")
            if (id == null) return MorningReport(null, false, null, null, null, null, null, false,
                opt("is_test") == true, emptyList(), emptyList(), emptyList())
            MorningReport(id, bool("active"), maybeNumber("started_at"), maybeNumber("ended_at"),
                maybeNumber("elapsed_ms"), maybeNumber("gap_ms"), maybeNumber("gap_count"), bool("truncated"), bool("is_test"),
                rows("rules").map { r ->
                    val group = if (r.txt("direction") == "any") r.getJSONArray("conditions").readRows(r.readOptions()) else emptyList()
                    val moves = if (group.isEmpty()) emptyList() else r.getJSONArray("max_moves").let { values ->
                        require(values.length() == group.size && r.txt("action") == (r.readOptions()?.action ?: "ring"))
                        List(values.length()) { i ->
                            if (values.isNull(i)) null else (values.get(i) as String).also {
                                require(group[i].movement && it.length <= 160 && it.toBigDecimalOrNull() != null)
                            }
                        }
                    }
                    val winner = r.winner(group.size)
                    require((winner != null) == (group.isNotEmpty() && r.bool("triggered")))
                    RuleSummary(r.txt("symbol"), group.firstOrNull() ?: AlarmCondition(r.txt("direction"), r.maybeText("target_price"),
                        r.maybeNumber("window_minutes")?.let { Math.toIntExact(it) }, r.maybeText("change_percent"),
                        r.readOptions()), r.txt("action"), r.price("low"), r.price("high"), r.ratio("max_move_percent"),
                        r.num("samples"), r.bool("partial"), r.bool("triggered"), group, moves, winner)
                }, rows("gaps").map { gap -> DataGap(gap.txt("symbol"), gap.num("started_at"),
                    gap.maybeNumber("ended_at"), gap.txt("reason")) },
                rows("events").map { e -> Delivery(e.txt("event_id"), e.txt("rule_id"), e.txt("symbol"), e.txt("action"), requireNotNull(e.price("trigger_price")),
                    e.txt("delivery_status"), e.num("market_event_time"), e.num("detected_at"),
                    e.maybeNumber("fcm_accepted_at"), e.maybeNumber("received_at"), e.maybeNumber("playback_requested_at"),
                    e.maybeNumber("playback_failed_at"), e.maybeNumber("dismissed_at"), e.maybeNumber("suppressed_at"), e.maybeNumber("retracted_at"), e.winner()) },
                opt("journal_error") == true, maybeNumber("market_ms"))
        }
    }
}
