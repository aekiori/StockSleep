package com.stocksleep.app.ui

import com.stocksleep.app.core.AlarmCondition
import com.stocksleep.app.core.AlarmRule
import com.stocksleep.app.core.Instrument
import com.stocksleep.app.core.NoticeState
import com.stocksleep.app.core.StoredEvent
import com.stocksleep.app.core.Validation
import com.stocksleep.app.core.grouped
import com.stocksleep.app.core.primaryCondition
import com.stocksleep.app.core.MAX_CONDITIONS
import com.stocksleep.app.network.connectionHealthStatus
import java.io.Serializable

internal enum class Page {
    Home, Editor, Sound, Settings, Permissions, Server, DeviceTest, TestSound, Night, Morning, Simulation;


    fun parent(): Page = when (this) {
        Sound, Simulation -> Editor
        TestSound -> DeviceTest
        Permissions, Server, DeviceTest -> Settings
        else -> Home
    }
}

enum class LinkState(val label: String, val retry: Boolean = true) {
    Unpaired("서버 미연결", false),
    Checking("서버 확인 중", false),
    Ready("서버 연결됨", false),
    Recording("기록 감시 연결됨", false),
    Waiting("시세 연결 대기"),
    NoDevice("원격 수신 미설정"),
    Offline("서버 연결 확인"),
    NoPc("PC 연결 끊김"),
    SyncError("동기화 확인 필요"),
    Stale("연결 재확인 필요")
}

// Unknown server messages must never grant a positive monitoring indicator.
private val ready = connectionHealthStatus(true, true, true, true, null)
private val recordReady = connectionHealthStatus(true, false, false, true, null, recordOnly = true)
private val waiting = connectionHealthStatus(true, true, true, false, null)
private val noPc = connectionHealthStatus(true, true, true, true, false)
private val noFcm = connectionHealthStatus(true, false, false, false, null)
private val noDevice = connectionHealthStatus(true, true, false, false, null)
private val syncError = connectionHealthStatus(false, true, true, false, null)
private fun fresh(stamp: Long, now: Long) = stamp > 0 && stamp <= now && now - stamp <= 120_000L

fun connectionState(configured: Boolean, status: String, checkedAt: Long, now: Long) = when {
    !configured -> LinkState.Unpaired
    status == "서버 확인 중" -> LinkState.Checking
    status == noPc -> LinkState.NoPc
    status == noDevice || status == noFcm -> LinkState.NoDevice
    status == syncError -> LinkState.SyncError
    status != ready && status != waiting && status != recordReady -> LinkState.Offline
    !fresh(checkedAt, now) -> LinkState.Stale
    status == recordReady -> LinkState.Recording
    status == waiting -> LinkState.Waiting
    else -> LinkState.Ready
}

enum class RuleStatus(val label: String) {
    Off("꺼짐"), OffPending("꺼짐 · 동기화 대기"), OffError("꺼짐 · 동기화 실패"),
    Pending("등록 대기"), Error("등록 확인 필요"), Reached("조건 도달 · 수신 확인 필요"),
    Disconnected("연결 대기"), Stale("감시 재확인 필요"), Checking("확인 중"),
    Waiting("감시 대기"), Monitoring("감시 중"), Scheduled("시간 대기"), Expired("시간 종료"),
    Recorded("기록 완료"), Notified("일반 알림 게시 요청 완료"), NoticeUnknown("일반 알림 게시 미확인"),
    NoticePending("일반 알림 게시 대기"), NoticeBlocked("일반 알림 게시 실패"), NoticeExpired("일반 알림 기한 만료")
}

data class RuleItem(val rule: AlarmRule, val status: RuleStatus)

data class HomeState(
    val items: List<RuleItem>, val link: LinkState,
    val missingPermissions: Int = 0, val storageError: String = ""
) {
    val activeCount get() = items.count { it.status == RuleStatus.Monitoring }
    val anyEnabled get() = items.any { it.rule.armed }
    val retry get() = link.retry || ((link == LinkState.Ready || link == LinkState.Recording) && items.any {
        it.status in setOf(RuleStatus.Stale, RuleStatus.Error, RuleStatus.OffError, RuleStatus.Waiting)
    })
}

fun homeState(
    rules: List<AlarmRule>, configured: Boolean, status: String, checkedAt: Long, now: Long,
    missingPermissions: Int = 0, storageError: String = "", events: List<StoredEvent> = emptyList()
): HomeState {
    val link = connectionState(configured, status, checkedAt, now)
    val notices = events.asSequence().filter { it.event.options?.action == "notify" }
        .associateBy { it.event.ruleId to it.event.activationId }
    val items = rules.filterNot { it.deleted }.map { rule ->
        val state = when {
            !rule.enabled && rule.syncState == "error" -> RuleStatus.OffError
            !rule.enabled && rule.syncState != "synced" -> RuleStatus.OffPending
            !rule.enabled -> RuleStatus.Off
            rule.serverTriggered && rule.options?.action == "record" -> RuleStatus.Recorded
            rule.serverTriggered && rule.options?.action == "notify" -> {
                val local = notices[rule.id to rule.activationId]?.takeIf {
                    it.event.ruleVersion == rule.version && (rule.consumedEventId == null || rule.consumedEventId == it.event.eventId)
                }
                when (local?.noticeAt(now)) {
                    NoticeState.Posted -> RuleStatus.Notified
                    NoticeState.Blocked -> RuleStatus.NoticeBlocked
                    NoticeState.Pending -> RuleStatus.NoticePending
                    NoticeState.Expired -> RuleStatus.NoticeExpired
                    else -> RuleStatus.NoticeUnknown
                }
            }
            rule.serverTriggered -> RuleStatus.Reached
            rule.options?.endAt?.let { now >= it } == true -> RuleStatus.Expired
            rule.options?.startAt?.let { now < it } == true -> RuleStatus.Scheduled
            rule.syncState == "pending" -> RuleStatus.Pending
            rule.syncState != "synced" -> RuleStatus.Error
            link == LinkState.Checking -> RuleStatus.Checking
            link == LinkState.Stale -> RuleStatus.Stale
            link == LinkState.Recording && rule.options?.action != "record" -> RuleStatus.Disconnected
            link != LinkState.Ready && link != LinkState.Waiting && link != LinkState.Recording -> RuleStatus.Disconnected
            !fresh(rule.lastSyncAt, now) -> RuleStatus.Stale
            (link == LinkState.Ready || link == LinkState.Recording) && rule.monitoring -> RuleStatus.Monitoring
            else -> RuleStatus.Waiting
        }
        RuleItem(rule, state)
    }
    return HomeState(items, link, missingPermissions, storageError)
}

internal val AlarmRule.armed get() = enabled && !(grouped && serverTriggered)

data class DraftErrors(val symbol: String? = null, val price: String? = null,
                       val minutes: String? = null, val percent: String? = null, val otherRow: Int? = null) {
    val valid get() = symbol == null && price == null && minutes == null && percent == null && otherRow == null
}

/** A row never carries a second symbol, action, stage or activation. */
data class ConditionDraft(val mode: String, val targetDirection: String = "lte", val price: String = "",
                          val minutes: String = "5", val percent: String = "") : Serializable {
    fun draft() = AlarmDraft(mode = mode, targetDirection = targetDirection, price = price,
        minutes = minutes, percent = percent)
    companion object {
        fun from(row: AlarmCondition) = ConditionDraft(if (row.movement) row.direction else "target",
            if (row.movement) "lte" else row.direction, row.targetPrice.orEmpty(), row.windowMinutes?.toString() ?: "5",
            row.changePercent.orEmpty())
    }
}

data class AlarmDraft(
    val id: String? = null, val symbol: String = "", val selectedName: String = "",
    val validated: Boolean = false, val mode: String = "target", val targetDirection: String = "lte",
    val price: String = "", val minutes: String = "5", val percent: String = "", val sound: String = "",
    val advanced: AdvancedDraft = AdvancedDraft(), val expectedVersion: Long? = null,
    val additional: List<ConditionDraft> = emptyList(), val stageMember: Boolean = false
) : Serializable {
    val grouped get() = additional.isNotEmpty()
    val firstRow get() = ConditionDraft(mode, targetDirection, price, minutes, percent)
    val rows get() = listOf(firstRow) + additional
    val groupAllowed get() = !stageMember && !advanced.staged && !advanced.extrasPresent() && advanced.anchor == "rolling"

    private fun withRows(next: List<ConditionDraft>): AlarmDraft {
        require(next.size in 1..MAX_CONDITIONS)
        val first = next.first()
        return copy(mode = first.mode, targetDirection = first.targetDirection, price = first.price,
            minutes = first.minutes, percent = first.percent, additional = next.drop(1))
    }
    fun addCondition(): AlarmDraft {
        require(groupAllowed)
        val last = rows.last()
        val next = when (last.mode) {
            "rise", "fall" -> last.copy(mode = if (last.mode == "rise") "fall" else "rise")
            else -> ConditionDraft("target", if (last.targetDirection == "lte") "gte" else "lte")
        }
        return withRows(rows + next)
    }
    fun updateRow(index: Int, value: ConditionDraft) = withRows(rows.toMutableList().apply { set(index, value) })
    fun removeRow(index: Int) = withRows(rows.toMutableList().apply { removeAt(index) })
    fun moveEarlier(index: Int) = withRows(rows.toMutableList().apply { add(index - 1, removeAt(index)) })
    val movement get() = mode != "target"
    val rolling get() = movement && advanced.anchor == "rolling"
    fun typed(text: String) = copy(symbol = text, selectedName = "", validated = false)
    fun picked(item: Instrument) = copy(symbol = item.symbol, selectedName = listOf(item.name, item.exchange)
        .filter { it.isNotBlank() }.joinToString(" · "), validated = true)

    fun errors(submitted: Boolean, includeSymbol: Boolean = true): DraftErrors {
        fun checkField(value: String, empty: String, validate: () -> Unit): String? {
            if (value.isBlank()) return if (submitted) empty else null
            return try { validate(); null } catch (e: IllegalArgumentException) { e.message ?: empty }
        }
        val ticker = if (includeSymbol) checkField(symbol, "종목을 입력해 주세요.") { Validation.symbol(symbol) } else null
        val other = additional.indexOfFirst { !it.draft().errors(submitted, includeSymbol = false).valid }
            .takeIf { it >= 0 }?.plus(2)
        return if (movement) DraftErrors(
            symbol = ticker, otherRow = other,
            minutes = if (rolling) checkField(minutes, "시간을 입력해 주세요.") { Validation.windowMinutes(minutes) } else null,
            percent = checkField(percent, "변동률을 입력해 주세요.") { Validation.percent(percent, mode) }
        ) else DraftErrors(symbol = ticker, otherRow = other, price = checkField(price, "목표가를 입력해 주세요.") { Validation.price(price) })
    }

    // Use the production decimal contract, never reformat through floating point.
    fun condition(): AlarmCondition = if (movement)
        AlarmCondition(mode, null, if (rolling) Validation.windowMinutes(minutes) else null, percent, advanced.options(true))
    else AlarmCondition(targetDirection, Validation.price(price), null, null, advanced.options(false))

    fun summary(forGroup: Boolean = false): String {
        val verb = if (forGroup) "감지해요" else "울려요"
        val condition = runCatching { condition() }.getOrNull()
        if (advanced.staged || condition?.options != null || (movement && !rolling) || advanced.action != "ring") {
            if (condition == null) return "조건과 알림 방식을 확인해 주세요."
            val result = if (advanced.staged) "1단계 ${advanced.firstPercent}% 일반 알림 · 2단계 기상 알람" else actionName(advanced.action)
            return "${condition.description()} · $result"
        }
        if (condition == null) return when (mode) {
            "rise" -> "최근 최저가에서 설정한 비율 이상 오르면 $verb."
            "fall" -> "최근 최고가에서 설정한 비율 이상 내리면 $verb."
            "target" -> if (targetDirection == "lte") "목표가와 같거나 낮아지면 $verb." else "목표가와 같거나 높아지면 $verb."
            else -> ""
        }
        return when (mode) {
            "rise" -> "최근 ${minutes}분 최저가보다 $percent% 이상 오르면 $verb."
            "fall" -> "최근 ${minutes}분 최고가보다 $percent% 이상 내리면 $verb."
            else -> "주가가 ${condition.description()}이면 $verb."
        }
    }

    companion object {
        fun edit(rule: AlarmRule) = AlarmDraft(
            id = rule.id, symbol = rule.symbol, validated = rule.instrumentValidated,
            mode = if (rule.primaryCondition.movement) rule.primaryCondition.direction else "target",
            targetDirection = if (rule.primaryCondition.movement) "lte" else rule.primaryCondition.direction,
            price = rule.primaryCondition.targetPrice.orEmpty(), minutes = rule.primaryCondition.windowMinutes?.toString() ?: "5",
            percent = rule.primaryCondition.changePercent.orEmpty(), sound = rule.soundUri,
            advanced = AdvancedDraft.from(rule.options), expectedVersion = rule.version,
            additional = rule.conditions.drop(1).map { ConditionDraft.from(it) }, stageMember = rule.stageGroup != null
        )
    }
}

// Identity matters even when a user types the same query twice (A → B → A).
class SearchRequest(val query: String)
data class SearchState(
    val pending: SearchRequest? = null, val results: List<Instrument> = emptyList(), val note: String = ""
) {
    fun complete(request: SearchRequest, currentText: String, found: List<Instrument>?): SearchState {
        if (pending !== request || request.query != currentText) return this
        return when {
            found == null -> SearchState(note = "검색에 연결하지 못했어요. 티커를 직접 입력해도 돼요.")
            found.isEmpty() -> SearchState(note = "검색 결과가 없어요. 티커를 확인해 주세요.")
            else -> SearchState(results = found.take(8))
        }
    }
}

data class EditorState(
    val draft: AlarmDraft, val soundName: String, val existing: RuleItem? = null,
    val search: SearchState = SearchState(), val submitted: Boolean = false,
    val error: String = "", val usable: Boolean = true
)
