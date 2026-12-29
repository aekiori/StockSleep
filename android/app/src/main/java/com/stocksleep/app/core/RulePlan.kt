package com.stocksleep.app.core

import java.math.BigDecimal
import java.util.UUID

/** Both stages are a single local transaction. Each remote rule has independent identity, ACKs and re-arming. */
data class RulePlan(
    val symbol: String, val condition: AlarmCondition, val sound: String,
    val validated: Boolean, val id: String? = null, val expectedVersion: Long? = null,
    val firstPercent: String? = null, val additional: List<AlarmCondition> = emptyList()
) {
    val grouped get() = additional.isNotEmpty()
    val rows get() = if (grouped) listOf(condition.copy(options = null)) + additional else emptyList()
    init {
        require(Validation.symbol(symbol) == symbol && condition.options?.peerSymbol != symbol)
        require((id == null) == (expectedVersion == null))
        if (grouped) {
            require(firstPercent == null) { "두 단계 알림은 조건 하나에만 설정할 수 있어요." }
            validateRows(rows, condition.options)
        }
        if (firstPercent != null) {
            require(id == null && condition.movement && condition.options?.action == null)
            require(Validation.percent(firstPercent, condition.direction) < BigDecimal(condition.changePercent!!)) {
                "1단계 일반 알림은 2단계 기상 알람보다 낮은 비율로 정해 주세요."
            }
        }
    }
    val stages: List<AlarmCondition> get() = if (firstPercent == null) listOf(condition) else
        listOf(condition.copy(changePercent = firstPercent,
            options = (condition.options ?: RuleOptions()).copy(action = "notify")), condition)

    fun apply(state: AlarmState, newId: () -> String = { UUID.randomUUID().toString() }): Pair<AlarmState, AlarmRule> {
        check(state.ringing.isEmpty()) { "울리는 알람을 먼저 꺼 주세요." }
        if (id != null) check(state.rules.singleOrNull { it.id == id && !it.deleted }?.version == expectedVersion) {
            "다른 변경이 있어요. 목록에서 다시 열어 주세요."
        }
        if (grouped) {
            require(id == null || state.rules.single { it.id == id }.stageGroup == null) {
                "두 단계로 만든 알람은 하나씩 따로 수정해 주세요."
            }
            return AlarmStateMachine.save(state, id, symbol, null, "any", sound, validated,
                options = condition.options, conditions = rows, newId = newId)
        }
        val group = if (firstPercent != null) newId() else null
        var updated = state
        var saved: AlarmRule? = null
        for (part in stages) {
            val result = AlarmStateMachine.save(updated, id, symbol, part.targetPrice, part.direction, sound,
                validated, part.windowMinutes, part.changePercent, part.options, group, newId = newId)
            updated = result.first
            saved = result.second
        }
        return updated to requireNotNull(saved)
    }
}
