package com.stocksleep.app.core

import org.json.JSONArray
import org.json.JSONObject

const val MAX_CONDITIONS = 8

/** Ordered basic rows share one identity, action and activation. Staged alerts use independent rules. */
internal fun validateRows(rows: List<AlarmCondition>, options: RuleOptions?) {
    require(rows.size in 2..MAX_CONDITIONS) { "여러 조건은 2~8개까지 넣을 수 있어요." }
    require(options == null || options == RuleOptions(action = options.action) && options.action != null) {
        "여러 조건에는 공통 알림 방식만 설정할 수 있어요."
    }
    rows.forEach { row ->
        require(row.options == null)
        row.targetPrice?.let { require(Validation.price(it) == it) }
    }
}

internal fun JSONArray.readRows(options: RuleOptions?): List<AlarmCondition> {
    require(length() in 2..MAX_CONDITIONS)
    return List(length()) { i ->
        val row = getJSONObject(i)
        val direction = row.get("direction") as String
        val keys = row.keys().asSequence().toSet()
        if (direction == "rise" || direction == "fall") {
            require(keys == setOf("direction", "window_minutes", "change_percent"))
            AlarmCondition(direction, null, row.get("window_minutes") as Int, row.get("change_percent") as String)
        } else {
            require(keys == setOf("direction", "target_price"))
            AlarmCondition(direction, row.get("target_price") as String, null, null)
        }
    }.also { validateRows(it, options) }
}

internal fun List<AlarmCondition>.asRows() = JSONArray().also { array ->
    forEach { c ->
        array.put(JSONObject().put("direction", c.direction).put("target_price", c.targetPrice)
            .put("window_minutes", c.windowMinutes).put("change_percent", c.changePercent))
    }
}

val AlarmRule.grouped get() = direction == "any"
val AlarmRule.primaryCondition get() = if (grouped) conditions.first() else condition
fun AlarmRule.description(): String = if (!grouped) condition.description()
    else conditions.mapIndexed { i, c -> "${i + 1}. ${c.description()}" }.joinToString("\n")

internal fun AlarmRule.matchesRow(event: AlarmEvent): Boolean {
    if (!grouped) return event.conditionIndex == null && condition.sameAs(event.condition)
    val index = event.conditionIndex ?: return false
    if (index !in 1..conditions.size || event.options != options) return false
    val winner = conditions[index - 1]
    if (winner != event.condition.copy(options = null)) return false
    // Only the server observes all prior trades. Reject any earlier crossing that can
    // already be proven with the supplied trigger and (if present) reference print.
    val trigger = Validation.tradePrice(event.triggerPrice)
    for (earlier in conditions.take(index - 1)) {
        if (!earlier.movement) {
            val target = Validation.tradePrice(earlier.targetPrice!!)
            if (if (earlier.direction == "lte") trigger <= target else trigger >= target) return false
        } else if (event.referenceMarketEventTime != null && event.referencePrice != null &&
            (earlier.windowMinutes!! >= winner.windowMinutes!! ||
                event.marketEventTime - event.referenceMarketEventTime < earlier.windowMinutes * 60_000L) &&
            movementReached(Validation.tradePrice(event.referencePrice), trigger, earlier.direction, earlier.changePercent!!)) {
            // Millisecond timestamps cannot prove inclusion exactly on a shorter window's ns boundary.
            return false
        }
    }
    return true
}
