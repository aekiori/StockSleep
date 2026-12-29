package com.stocksleep.app.network

import com.stocksleep.app.core.*
import org.json.JSONObject

internal fun ruleBody(rule: AlarmRule): JSONObject = JSONObject()
    .put("symbol", rule.symbol).put("currency", "USD").put("direction", rule.direction)
    .put("version", rule.version).put("activation_id", rule.activationId)
    .put("enabled", rule.enabled).put("deleted", rule.deleted)
    .apply {
        if (rule.grouped) put("conditions", rule.conditions.asRows())
        else if (rule.condition.movement) {
            rule.windowMinutes?.let { put("window_minutes", it) }
            put("change_percent", rule.changePercent)
        } else put("target_price", rule.targetPrice)
        rule.options?.let { put("options", it.json()) }
    }

internal data class RuleReceipt(
    val monitoring: Boolean, val instrumentValidated: Boolean, val triggered: Boolean, val registeredAt: Long,
    val consumedEventId: String? = null
)

private fun JSONObject.integer(key: String): Long = when (val value = get(key)) {
    is Int -> value.toLong()
    is Long -> value
    else -> error("invalid_integer")
}

/** A consumed activation is OFF on the server even during delivery. Never overwrite local intent. */
internal fun ruleReceipt(rule: AlarmRule, response: JSONObject, confirmedLiveList: Boolean = false): RuleReceipt {
    val accepted = response.optJSONObject("rule") ?: response
    val triggered = accepted.opt("triggered") == true || response.opt("triggered") == true
    check(accepted.get("rule_id") == rule.id && accepted.integer("version") == rule.version &&
        accepted.get("activation_id") == rule.activationId && accepted.get("symbol") == rule.symbol &&
        accepted.get("currency") == "USD" && accepted.get("direction") == rule.direction &&
        accepted.get("deleted") == rule.deleted && accepted.get("enabled") == (rule.enabled && !triggered))
    check(!accepted.has("reference_price") && !accepted.has("reference_market_event_time") && !accepted.has("evidence"))
    check(accepted.readOptions() == rule.options)
    check(!accepted.has("condition_index") && accepted.has("conditions") == rule.grouped)
    var consumedEventId: String? = null
    if (rule.grouped) {
        check(!accepted.has("window_minutes") && !accepted.has("change_percent") && !accepted.has("target_price"))
        check(accepted.getJSONArray("conditions").readRows(rule.options) == rule.conditions)
        check(accepted.get("triggered") == triggered)
        if (triggered) consumedEventId = checkedId(accepted.get("triggered_event_id") as String)
        else check(accepted.isNull("triggered_event_id"))
        check(rule.consumedEventId == null || rule.consumedEventId == consumedEventId)
    } else if (rule.condition.movement) {
        check(!accepted.has("target_price") && accepted.get("change_percent") == rule.changePercent)
        if (rule.windowMinutes == null) check(!accepted.has("window_minutes"))
        else check(accepted.integer("window_minutes") == rule.windowMinutes.toLong())
    } else {
        check(!accepted.has("window_minutes") && !accepted.has("change_percent") && accepted.get("target_price") == rule.targetPrice)
    }
    val registeredAt = accepted.integer("registered_at")
    check(registeredAt > 0 && (rule.registeredAt == 0L || rule.registeredAt == registeredAt))
    return RuleReceipt(rule.enabled && !rule.deleted && !triggered &&
        response.opt("monitoring") == true && (response.opt("is_test") == false || (!response.has("is_test") && confirmedLiveList)),
        response.opt("instrument_validated") == true, triggered, registeredAt, consumedEventId)
}
