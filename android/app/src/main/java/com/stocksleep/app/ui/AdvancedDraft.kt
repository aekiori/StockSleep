package com.stocksleep.app.ui

import com.stocksleep.app.core.*
import java.io.Serializable
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

data class AdvancedDraft(
    val anchor: String = "rolling", val action: String = "ring", val hold: String = "", val volume: String = "",
    val usePeer: Boolean = false, val peer: String = "", val peerDirection: String = "rise", val peerPercent: String = "",
    val startAt: Long? = null, val endAt: Long? = null, val staged: Boolean = false, val firstPercent: String = ""
) : Serializable {
    val limited get() = startAt != null || endAt != null
    fun options(movement: Boolean): RuleOptions? {
        val seconds = if (movement || hold.isEmpty()) null else hold.toIntOrNull()?.takeIf { it.toString() == hold && it in 1..3600 }
            ?: throw IllegalArgumentException("유지 시간은 1~3600초로 입력해 주세요.")
        if (volume.isNotEmpty()) require(runCatching { Validation.percent(volume, "rise") }.isSuccess) {
            "거래량 배수를 0보다 큰 숫자로 입력해 주세요."
        }
        val selectedPeer = if (usePeer) Validation.symbol(peer) else null
        val result = RuleOptions(
            anchor.takeIf { movement && it != "rolling" }, seconds, volume.ifEmpty { null },
            selectedPeer, peerDirection.takeIf { usePeer }, peerPercent.takeIf { usePeer },
            startAt, endAt, action.takeUnless { it == "ring" }
        )
        return result.takeUnless { it == RuleOptions() }
    }
    fun extrasPresent() = hold.isNotEmpty() || volume.isNotEmpty() || usePeer || limited
    fun tonight(now: Long): AdvancedDraft {
        val (start, end) = ExchangeTime.next(now) ?: return copy(startAt = now, endAt = now + 12 * 3600_000L)
        return copy(startAt = start, endAt = end)
    }
    companion object {
        fun from(o: RuleOptions?) = AdvancedDraft(o?.anchor ?: "rolling", o?.action ?: "ring",
            o?.holdSeconds?.toString().orEmpty(), o?.volumeMultiple.orEmpty(), o?.peerSymbol != null,
            o?.peerSymbol.orEmpty(), o?.peerDirection ?: "rise", o?.peerPercent.orEmpty(), o?.startAt, o?.endAt)
    }
}

internal fun shortTime(at: Long) = DateTimeFormatter.ofPattern("MM.dd HH:mm").format(Instant.ofEpochMilli(at).atZone(ZoneId.systemDefault()))
internal fun actionName(action: String?) = when (action) {
    "notify" -> "일반 알림"
    "record" -> "기록만"
    "ring", null -> "기상 알람"
    else -> "방식 미확인"
}

internal fun AlarmDraft.plan(now: Long): RulePlan {
    val ticker = Validation.symbol(symbol)
    require(advanced.endAt == null || advanced.endAt > now) { "감시 시간이 지났어요. 새 시간을 선택해 주세요." }
    require(!grouped || groupAllowed) { "고급 조건과 두 단계 알림은 한 줄로 설정해 주세요." }
    return RulePlan(ticker, condition(), sound, validated, id, expectedVersion, advanced.firstPercent.takeIf { advanced.staged },
        additional.map { it.draft().condition() })
}
