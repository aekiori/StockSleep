package com.stocksleep.app.core

import org.json.JSONObject
import java.math.BigDecimal
import java.time.Instant
import java.time.ZoneId

data class RuleOptions(
    val anchor: String? = null, val holdSeconds: Int? = null, val volumeMultiple: String? = null,
    val peerSymbol: String? = null, val peerDirection: String? = null, val peerPercent: String? = null,
    val startAt: Long? = null, val endAt: Long? = null, val action: String? = null
) {
    init {
        require(anchor == null || anchor == "activation" || anchor == "open_gap")
        require(anchor != "open_gap" || volumeMultiple == null) { "개장 갭에는 직전 거래량 비교를 쓸 수 없어요." }
        require(action == null || action == "notify" || action == "record")
        require(holdSeconds == null || holdSeconds in 1..3600) { "유지 시간은 1~3600초로 입력해 주세요." }
        if (volumeMultiple != null) Validation.percent(volumeMultiple, "rise")
        if (peerSymbol != null || peerDirection != null || peerPercent != null) {
            require(Validation.symbol(requireNotNull(peerSymbol)) == peerSymbol)
            Validation.percent(requireNotNull(peerPercent), requireNotNull(peerDirection))
        }
        if (startAt != null || endAt != null) require(startAt != null && startAt >= 0 && endAt != null && endAt > startAt && endAt <= Long.MAX_VALUE / 1_000_000L) {
            "종료 시각을 시작 시각보다 늦게 정해 주세요."
        }
    }
    fun json(): JSONObject = JSONObject().put("anchor", anchor).put("hold_seconds", holdSeconds)
        .put("volume_multiple", volumeMultiple).put("peer_symbol", peerSymbol).put("peer_direction", peerDirection)
        .put("peer_percent", peerPercent).put("start_at", startAt).put("end_at", endAt).put("action", action)
    fun activeAt(at: Long) = startAt == null || (at >= startAt && at < requireNotNull(endAt))
    fun summary() = listOfNotNull(
        holdSeconds?.let { "${it}초 유지" }, volumeMultiple?.let { "거래량 ${it}배 이상" },
        peerSymbol?.let { "$it 5분 $peerPercent% 이상 ${if (peerDirection == "rise") "급등" else "급락"}" }
    ).joinToString(" · ")
}

data class EventEvidence(
    val holdStartedAt: Long? = null, val volumeNow: Long? = null, val volumeBefore: Long? = null,
    val peerPrice: String? = null, val peerReferencePrice: String? = null, val peerAt: Long? = null,
    val peerReferenceAt: Long? = null, val openPrice: String? = null, val openAt: Long? = null
) {
    fun json() = JSONObject().put("hold_started_at", holdStartedAt).put("volume_now", volumeNow)
        .put("volume_before", volumeBefore).put("peer_price", peerPrice).put("peer_reference_price", peerReferencePrice)
        .put("peer_at", peerAt).put("peer_reference_at", peerReferenceAt).put("open_price", openPrice).put("open_at", openAt)
}

internal fun JSONObject.textOrNull(key: String): String? =
    if (!has(key)) null else requireNotNull(get(key) as? String) { "invalid_$key" }

internal fun JSONObject.int64(key: String): Long? = if (!has(key)) null else when (val n = get(key)) {
    is Int -> n.toLong()
    is Long -> n
    else -> throw IllegalArgumentException("invalid_$key")
}

internal fun JSONObject.readOptions(): RuleOptions? {
    if (!has("options")) return null
    val obj = requireNotNull(optJSONObject("options"))
    val seconds = obj.int64("hold_seconds")?.also { require(it in 1..3600) }?.toInt()
    val options = RuleOptions(obj.textOrNull("anchor"), seconds, obj.textOrNull("volume_multiple"),
        obj.textOrNull("peer_symbol"), obj.textOrNull("peer_direction"), obj.textOrNull("peer_percent"),
        obj.int64("start_at"), obj.int64("end_at"), obj.textOrNull("action"))
    require(obj.length() > 0 && obj.length() == options.json().length())
    return options
}

internal fun JSONObject.readEvidence(): EventEvidence? {
    if (!has("evidence")) return null
    val obj = requireNotNull(optJSONObject("evidence"))
    val evidence = EventEvidence(obj.int64("hold_started_at"), obj.int64("volume_now"), obj.int64("volume_before"),
        obj.textOrNull("peer_price"), obj.textOrNull("peer_reference_price"), obj.int64("peer_at"),
        obj.int64("peer_reference_at"), obj.textOrNull("open_price"), obj.int64("open_at"))
    require(obj.length() > 0 && obj.length() == evidence.json().length())
    return evidence
}

// The Android JSON parser accepts non-JSON syntax and duplicate keys. FCM carries flat ASCII fields only.
private val atom = Regex(""""([a-z_]+)"\s*:\s*(?:"[a-zA-Z0-9_.-]+"|0|[1-9][0-9]{0,18})""")
internal fun parseExtras(data: Map<String, String>): JSONObject {
    val result = JSONObject()
    for (key in listOf("options", "evidence")) {
        val value = data[key] ?: continue
        require(value.length in 3..4096 && value.first() == '{' && value.last() == '}')
        val keys = mutableSetOf<String>()
        value.drop(1).dropLast(1).split(',').forEach {
            val match = requireNotNull(atom.matchEntire(it.trim()))
            require(keys.add(match.groupValues[1]))
        }
        val json = try { JSONObject(value) } catch (_: Exception) { throw IllegalArgumentException("invalid_$key") }
        require(json.length() == keys.size)
        result.put(key, json)
    }
    return result
}

internal fun movementReached(reference: BigDecimal, price: BigDecimal, direction: String, percent: String): Boolean {
    val delta = if (direction == "rise") price - reference else reference - price
    return delta * BigDecimal("100") >= reference * BigDecimal(percent)
}

internal fun AlarmEvent.checkExtras() {
    val o = options
    val e = evidence
    require(o?.action != "record" && o?.peerSymbol != symbol)
    require(o == null || o.activeAt(marketEventTime))
    val held = o?.holdSeconds != null
    val volume = o?.volumeMultiple != null
    val peer = o?.peerSymbol != null
    val opening = o?.anchor == "open_gap"
    require((e != null) == (held || volume || peer || opening))
    if (e == null) return
    require((e.holdStartedAt != null) == held)
    require((e.volumeBefore != null) == volume && (e.volumeNow != null) == volume)
    require((e.peerPrice != null) == peer && (e.peerReferencePrice != null) == peer &&
        (e.peerAt != null) == peer && (e.peerReferenceAt != null) == peer)
    require((e.openAt != null) == opening && (e.openPrice != null) == opening)
    if (held) {
        val start = requireNotNull(e.holdStartedAt)
        require(start in 1..marketEventTime && marketEventTime - start >= o!!.holdSeconds!! * 1000L && o.activeAt(start))
        require(exchangeDate(start) == exchangeDate(marketEventTime))
    }
    if (volume) {
        val previous = requireNotNull(e.volumeBefore)
        val latest = requireNotNull(e.volumeNow)
        require(previous > 0 && latest > 0 &&
            BigDecimal(latest) >= BigDecimal(previous) * BigDecimal(o!!.volumeMultiple!!))
    }
    if (peer) {
        val at = requireNotNull(e.peerAt)
        val ref = requireNotNull(e.peerReferenceAt)
        require(ref in 1..at && at <= marketEventTime && marketEventTime - at <= PEER_FRESH_MS && at - ref <= 300_000L)
        require(o!!.activeAt(ref) && exchangeDate(ref) == exchangeDate(marketEventTime))
        require(movementReached(Validation.tradePrice(e.peerReferencePrice!!), Validation.tradePrice(e.peerPrice!!),
            o.peerDirection!!, o.peerPercent!!))
    }
    if (opening) {
        val at = requireNotNull(e.openAt)
        require(at > 0 && marketEventTime - at in 0..5000 && o!!.activeAt(at))
        require(ExchangeTime.validOpening(at, requireNotNull(referenceMarketEventTime)))
        Validation.tradePrice(e.openPrice!!)
    }
}

private val exchange = ZoneId.of("America/New_York")
internal fun exchangeDate(epoch: Long) = Instant.ofEpochMilli(epoch).atZone(exchange).toLocalDate()
internal const val PEER_FRESH_MS = 5_000L
