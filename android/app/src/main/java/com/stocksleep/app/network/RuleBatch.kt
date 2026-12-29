package com.stocksleep.app.network

import org.json.JSONArray
import org.json.JSONObject

private const val FULL_LIST_LIMIT = 64
private const val BATCH_SIZE = 32

internal data class ObservedRule(val body: JSONObject, val requestedAt: Long)

internal fun ruleBatchBody(ids: List<String>): JSONObject {
    require(ids.size in 1..BATCH_SIZE && ids.distinct().size == ids.size)
    val op = JSONObject().put("op", "rule_batch").put("rule_ids", JSONArray(ids.map(::checkedId)))
    return JSONObject().put("night", op)
}

private fun checkedBatch(ids: List<String>, raw: String): Map<String, JSONObject> {
    val result = JSONObject(raw)
    val seen = ruleIndex(result.getJSONArray("rules"))
    val left = ids.toMutableSet()
    for (id in seen.keys) check(left.remove(id))
    val missing = result.getJSONArray("missing")
    for (i in 0 until missing.length()) check(left.remove(missing.get(i) as String))
    check(left.isEmpty())
    return seen
}

/** Stage every page before comparing or repairing any row. A missing ID must be explicitly
 * reported by the server. The unpaged endpoint can also contain unrelated historical rows.
 */
internal fun readRuleIndex(
    ids: List<String>, now: () -> Long, drainAcks: () -> Unit, getAll: () -> String,
    getBatch: (JSONObject) -> String
): Map<String, ObservedRule> {
    if (ids.isEmpty()) return emptyMap()
    require(ids.distinct().size == ids.size)
    if (ids.size <= FULL_LIST_LIMIT) {
        drainAcks()
        val at = now()
        try {
            return ruleIndex(JSONArray(getAll())).mapValues { ObservedRule(it.value, at) }
        } catch (failure: ApiException) {
            if (failure.code != 502 || !failure.ruleListTooLarge) throw failure
        }
    }
    val result = mutableMapOf<String, ObservedRule>()
    for (group in ids.chunked(BATCH_SIZE)) {
        drainAcks()
        val at = now()
        val rows = checkedBatch(group, getBatch(ruleBatchBody(group)))
        for ((id, row) in rows) result[id] = ObservedRule(row, at)
    }
    return result
}
