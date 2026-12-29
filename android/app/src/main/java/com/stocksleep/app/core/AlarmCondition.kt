package com.stocksleep.app.core

import java.math.BigDecimal

/** One checked shape for form saves, HTTP, persisted rules and received events. */
data class AlarmCondition(
    val direction: String,
    val targetPrice: String?,
    val windowMinutes: Int?,
    val changePercent: String?,
    val options: RuleOptions? = null
) {
    val movement get() = direction == "rise" || direction == "fall"
    val title get() = when (direction) {
        "rise" -> "급등"
        "fall" -> "급락"
        else -> "목표가 도달"
    }
    val referenceLabel get() = if (options?.anchor == "open_gap") "전일 종가" else when (direction) {
        "rise" -> "최저가"
        "fall" -> "최고가"
        else -> error("목표가에는 변동 기준이 없어요.")
    }

    init {
        require(options == null || options != RuleOptions())
        if (movement) {
            require(options?.holdSeconds == null)
            require(targetPrice == null && if (options?.anchor == null) windowMinutes != null && windowMinutes in 1..390 else windowMinutes == null) {
                "급등·급락에는 목표가 없이 1~390분을 설정해 주세요."
            }
            Validation.percent(requireNotNull(changePercent) { "변동률을 입력해 주세요." }, direction)
        } else {
            require(direction == "lte" || direction == "gte")
            require(windowMinutes == null && changePercent == null && options?.anchor == null) { "목표가에는 시간과 변동률을 넣을 수 없어요." }
            // Old schema-1 local drafts could contain leading zeroes. Keep those rows editable.
            require(targetPrice != null && legacyPrice.matches(targetPrice) && BigDecimal(targetPrice).signum() > 0) {
                "목표 가격을 확인해 주세요."
            }
        }
    }

    fun sameAs(other: AlarmCondition): Boolean =
        options == other.options && direction == other.direction && windowMinutes == other.windowMinutes &&
            BigDecimal(changePercent ?: targetPrice!!).compareTo(BigDecimal(other.changePercent ?: other.targetPrice!!)) == 0

    fun description(): String {
        val primary = when (options?.anchor) {
            "activation" -> "감시 시작 후 $referenceLabel 대비 $changePercent% 이상 $title"
            "open_gap" -> "전일 종가 대비 시가 $changePercent% 이상 $title"
            else -> if (movement) "최근 ${windowMinutes}분 $referenceLabel 대비 $changePercent% 이상 $title"
                else "$${targetPrice} ${if (direction == "lte") "이하" else "이상"}"
        }
        return listOf(primary, options?.summary().orEmpty()).filter { it.isNotBlank() }.joinToString(" · ")
    }

    companion object {
        private val legacyPrice = Regex("[0-9]{1,12}(\\.[0-9]{1,12})?")
    }
}

val AlarmRule.condition get() = AlarmCondition(direction, targetPrice, windowMinutes, changePercent, options)
val AlarmEvent.condition get() = AlarmCondition(direction, targetPrice, windowMinutes, changePercent, options)

/** The server owns session/trade eligibility and extrema. Recheck the supplied pair independently. */
internal fun AlarmEvent.matchesThreshold(): Boolean {
    val condition = condition
    checkExtras()
    val trigger = Validation.tradePrice(triggerPrice)
    if (!condition.movement) {
        require(referencePrice == null && referenceMarketEventTime == null)
        val target = Validation.tradePrice(requireNotNull(targetPrice))
        return if (direction == "lte") trigger <= target else trigger >= target
    }
    val reference = Validation.tradePrice(requireNotNull(referencePrice))
    val referenceTime = requireNotNull(referenceMarketEventTime)
    require(referenceTime in 1..marketEventTime)
    when (options?.anchor) {
        "open_gap" -> return movementReached(reference, Validation.tradePrice(evidence!!.openPrice!!), direction, changePercent!!)
        "activation" -> require(exchangeDate(referenceTime) == exchangeDate(marketEventTime))
        else -> require(marketEventTime - referenceTime <= windowMinutes!! * 60_000L)
    }
    require(options?.activeAt(referenceTime) != false)
    return movementReached(reference, trigger, direction, changePercent!!)
}

fun AlarmEvent.alertTitle(): String = when {
    isWatchdog -> "감시 상태를 확인할 수 없어요"
    isLocalTest -> "LOCAL TEST · 기기 알람 시험"
    isTest -> "REMOTE TEST · $symbol ${condition.title}"
    else -> "$symbol ${condition.title}"
} + conditionIndex?.let { " · 조건 ${it}번" }.orEmpty()

fun AlarmEvent.alertDetails(): String {
    if (isWatchdog) return "폰 통신과 PC의 시세·발송 상태를 확인해 주세요. 가격 알람 설정은 그대로예요."
    if (isLocalTest) return "기기에서 예약한 시험이에요."
    val basis = if (condition.movement) " · 기준 ${condition.referenceLabel} $${referencePrice}" else ""
    val opening = evidence?.openPrice?.let { " · 시가 $$it" }.orEmpty()
    return "${condition.description()}$basis$opening · 감지 가격 $${triggerPrice} (USD)"
}
