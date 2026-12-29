package com.stocksleep.app.core

import java.math.BigDecimal
import java.net.URI
import java.util.Locale
import java.util.UUID

data class AlarmRule(
    val id: String, val symbol: String, val targetPrice: String?,
    val direction: String = "lte", val soundUri: String = "", val enabled: Boolean = false,
    val version: Long = 1, val activationId: String, val deleted: Boolean = false,
    val syncState: String = "pending", val lastError: String = "",
    val instrumentValidated: Boolean = false, val monitoring: Boolean = false,
    val lastSyncAt: Long = 0, val serverTriggered: Boolean = false,
    val windowMinutes: Int? = null, val changePercent: String? = null,
    val registeredAt: Long = 0, val options: RuleOptions? = null, val stageGroup: String? = null,
    val conditions: List<AlarmCondition> = emptyList(), val consumedEventId: String? = null
) {
    init {
        if (direction == "any") {
            require(targetPrice == null && changePercent == null && windowMinutes == null && stageGroup == null)
            validateRows(conditions, options)
        } else require(conditions.isEmpty() && consumedEventId == null)
        require(consumedEventId == null || (serverTriggered && consumedEventId.isNotBlank()))
    }
}
data class AlarmEvent(
    val eventId: String, val ruleId: String, val ruleVersion: Long,
    val activationId: String, val symbol: String, val targetPrice: String?,
    val triggerPrice: String, val direction: String, val marketEventTime: Long,
    val detectedAt: Long, val expiresAt: Long, val isTest: Boolean = false,
    val currency: String = "USD", val isLocalTest: Boolean = false,
    val windowMinutes: Int? = null, val changePercent: String? = null,
    val referencePrice: String? = null, val referenceMarketEventTime: Long? = null,
    val options: RuleOptions? = null, val evidence: EventEvidence? = null, val conditionIndex: Int? = null,
    val isWatchdog: Boolean = false
) {
    val isLocalOnly get() = isLocalTest || isWatchdog
    internal val reservedForWatchdog get() = eventId.startsWith("watchdog-") || ruleId == "__watchdog__"
    internal fun checkWatchdog() {
        require(isWatchdog && !isLocalTest && !isTest && ruleId == "__watchdog__" && symbol == "WATCHDOG")
        val incident = eventId.removePrefix("watchdog-")
        require(incident != eventId && UUID.fromString(incident).toString() == incident)
        require(activationId.isNotBlank() && direction == "lte" && targetPrice == "1" && triggerPrice == "1")
        require(options == null && evidence == null && conditionIndex == null && referencePrice == null &&
            referenceMarketEventTime == null && windowMinutes == null && changePercent == null)
    }
}

// null is also the pre-v5 state of a price notification. Its outcome is unknown, never auto-repost it.
enum class NoticeState { Pending, Blocked, Posted, Expired, Cancelled }
data class StoredEvent(
    val event: AlarmEvent, val dismissed: Boolean = false, val receivedAt: Long,
    val playbackRequestedAt: Long = 0, val audioStartedAt: Long = 0,
    val lastFailure: String = "", val dismissedAt: Long? = null, val notice: NoticeState? = null
) {
    val pendingNotice get() = notice == NoticeState.Pending || notice == NoticeState.Blocked
    fun noticeAt(now: Long) = if (pendingNotice && event.expiresAt <= now) NoticeState.Expired else notice
}
data class PendingAck(val eventId: String, val stage: String, val serverUrl: String = "", val deviceId: String = "")
data class Instrument(val symbol: String, val name: String, val exchange: String, val currency: String = "USD")
data class ConnectionSettings(val serverUrl: String = "", val deviceId: String = "", val deviceToken: String = "", val sitesAccessToken: String = "") {
    val configured: Boolean get() = serverUrl.isNotBlank() && deviceId.isNotBlank() && deviceToken.isNotBlank() &&
        runCatching { Validation.connection(this, allowDebugLoopback = true) }.isSuccess

    fun samePairingAs(other: ConnectionSettings): Boolean =
        serverUrl == other.serverUrl && deviceId == other.deviceId && deviceToken == other.deviceToken

    internal fun stateForConnectionChange(previous: ConnectionSettings, state: AlarmState, newActivation: () -> String): AlarmState {
        // The Sites key opens the same pairing; rotating it must not dismiss an alarm or rearm a rule.
        if (samePairingAs(previous)) return state
        val dismissed = AlarmStateMachine.dismissAll(state, newActivation).cancelNotices()
        return dismissed.copy(rules = dismissed.rules.map { it.copy(version = it.version + 1, activationId = newActivation(),
            syncState = "pending", monitoring = false, serverTriggered = false, consumedEventId = null,
            enabled = it.enabled && !(it.grouped && it.serverTriggered), lastSyncAt = 0, registeredAt = 0) })
    }
}
data class AlarmState(
    val rules: List<AlarmRule> = emptyList(), val events: List<StoredEvent> = emptyList(),
    val pendingAcks: List<PendingAck> = emptyList(), val scheduledTestId: String = "",
    val scheduledTestAt: Long = 0, val scheduledTestSound: String = "",
    val lastSoundConfirmedAt: Long = 0, val diagnostic: String = ""
) {
    val ringing: List<AlarmEvent> get() = events.filter { !it.dismissed && it.event.options?.action == null }.map { it.event }
    internal fun cancelNotices(ruleId: String? = null) = copy(events = events.map {
        if (it.pendingNotice && (ruleId == null || it.event.ruleId == ruleId)) it.copy(notice = NoticeState.Cancelled) else it
    })
    internal fun noticeFor(event: AlarmEvent, now: Long): NoticeState? {
        val row = events.firstOrNull { it.event == event && it.pendingNotice } ?: return null
        if (event.options?.action != "notify" || event.isLocalOnly) return null
        if (rules.none { it.id == event.ruleId && it.version == event.ruleVersion && it.activationId == event.activationId &&
                it.enabled && !it.deleted && it.symbol == event.symbol && it.matchesRow(event) &&
                (it.consumedEventId == null || it.consumedEventId == event.eventId) }) return NoticeState.Cancelled
        return row.noticeAt(now)
    }
}
data class EventDecision(val state: AlarmState, val accepted: Boolean, val reason: String)

object Validation {
    private val symbolPattern = Regex("[A-Z][A-Z0-9.\\-]{0,14}")
    private val decimalPattern = Regex("(?:0|[1-9][0-9]{0,11})(\\.[0-9]{1,12})?")
    private val tradePricePattern = Regex("(?:0|[1-9][0-9]*)(\\.[0-9]+)?")
    private val minutesPattern = Regex("[1-9][0-9]{0,2}")
    fun symbol(value: String): String = value.trim().uppercase(Locale.ROOT).also {
        require(symbolPattern.matches(it)) { "종목 기호를 확인해 주세요." }
    }
    fun price(value: String): String = value.trim().also {
        require(decimalPattern.matches(it) && BigDecimal(it) > BigDecimal.ZERO) { "목표 가격은 0보다 크게, 정수와 소수 각각 12자리까지 입력해 주세요. 앞에 불필요한 0은 빼 주세요." }
    }
    // Trades use the server's plain-decimal limit. Never convert prices or percentages to Double.
    fun tradePrice(value: String): BigDecimal {
        require(value.length <= 128 && tradePricePattern.matches(value))
        return BigDecimal(value).also { require(it.signum() > 0) }
    }
    fun windowMinutes(value: String): Int {
        require(minutesPattern.matches(value) && value.toInt() in 1..390) { "최근 몇 분을 볼지 1~390 사이의 정수로 입력해 주세요." }
        return value.toInt()
    }
    fun percent(value: String, direction: String): BigDecimal {
        require(decimalPattern.matches(value) && BigDecimal(value).signum() > 0) {
            "변동률은 0보다 크게, 정수와 소수 각각 12자리까지 입력해 주세요. 앞에 불필요한 0은 빼 주세요."
        }
        return BigDecimal(value).also {
            require(direction == "rise" || direction == "fall")
            require(direction != "fall" || it < BigDecimal("100")) { "급락은 100% 미만으로 입력해 주세요." }
        }
    }
    fun serverUrl(value: String, allowDebugLoopback: Boolean): String {
        if (value.isBlank()) return ""
        val uri = URI(value.trim())
        require(uri.userInfo == null && uri.query == null && uri.fragment == null && uri.host != null) { "서버 주소 형식을 확인해 주세요." }
        val debugLoopback = allowDebugLoopback && uri.scheme == "http" && uri.host in setOf("localhost", "127.0.0.1")
        require(uri.scheme == "https" || debugLoopback) { "HTTPS 서버 주소가 필요해요." }
        if (isSitesHost(uri.host)) require(uri.rawPath.isNullOrEmpty() || uri.rawPath == "/") { "Sites 주소는 경로 없는 HTTPS 주소로 입력해 주세요." }
        return value.trim().trimEnd('/')
    }
    fun isSitesServerUrl(value: String): Boolean = runCatching {
        val uri = URI(value.trim())
        uri.scheme == "https" && isSitesHost(uri.host)
    }.getOrDefault(false)
    private fun isSitesHost(host: String?): Boolean = host?.lowercase(Locale.ROOT)?.endsWith(".chatgpt.site") == true
    fun sitesAccessToken(value: String): String = value.also {
        require(it.isEmpty() || (it.length >= 32 && it.none { character -> character.isWhitespace() || character.isISOControl() })) {
            "Sites 연결 키는 32자 이상이며 공백이나 줄바꿈을 포함할 수 없어요."
        }
    }
    fun connection(settings: ConnectionSettings, allowDebugLoopback: Boolean): ConnectionSettings {
        require(!settings.deviceToken.contains('\n') && !settings.deviceToken.contains('\r')) { "인증 토큰 형식을 확인해 주세요." }
        val validated = settings.copy(serverUrl = serverUrl(settings.serverUrl, allowDebugLoopback),
            deviceId = settings.deviceId.trim(), deviceToken = settings.deviceToken.trim(), sitesAccessToken = sitesAccessToken(settings.sitesAccessToken))
        require(validated.deviceId.matches(Regex("[A-Za-z0-9_-]{1,100}"))) { "기기 ID는 영문·숫자·하이픈·밑줄로 입력해 주세요." }
        if (isSitesServerUrl(validated.serverUrl)) require(validated.sitesAccessToken.isNotEmpty()) { "비공개 Sites에 연결하려면 Sites 연결 키를 입력해 주세요." }
        else require(validated.sitesAccessToken.isEmpty()) { "Sites 연결 키는 chatgpt.site 주소에만 저장할 수 있어요. 새 서버에서는 키를 지워 주세요." }
        return validated
    }
}

/** Pure reducer. Every resulting state is durably committed before Android side effects. */
object AlarmStateMachine {
    fun save(state: AlarmState, existingId: String?, symbol: String, price: String?, direction: String,
             sound: String, validated: Boolean, windowMinutes: Int? = null, changePercent: String? = null,
             options: RuleOptions? = null, stageGroup: String? = null,
             conditions: List<AlarmCondition> = emptyList(),
             newId: () -> String = { UUID.randomUUID().toString() }): Pair<AlarmState, AlarmRule> {
        val old = existingId?.let { id -> state.rules.firstOrNull { it.id == id && !it.deleted } ?: error("삭제된 알람은 수정할 수 없어요.") }
        val ticker = Validation.symbol(symbol)
        require(ticker != options?.peerSymbol) { "비교 종목은 다른 티커로 설정해 주세요." }
        val target = price?.let(Validation::price)
        if (direction != "any") AlarmCondition(direction, target, windowMinutes, changePercent, options)
        val rule = AlarmRule(old?.id ?: newId(), ticker, target,
            direction, sound, enabled = old?.let { it.enabled && !(it.grouped && it.serverTriggered) } ?: true, version = old?.version?.plus(1) ?: 1,
            activationId = newId(), instrumentValidated = validated, windowMinutes = windowMinutes, changePercent = changePercent,
            options = options, stageGroup = stageGroup ?: old?.stageGroup, conditions = conditions.toList())
        val invalidated = old?.let { invalidateEvents(state, it.id) } ?: state
        return invalidated.copy(rules = invalidated.rules.filterNot { it.id == rule.id } + rule) to rule
    }
    fun setEnabled(state: AlarmState, id: String, enabled: Boolean, newActivation: String): AlarmState {
        val rule = state.rules.firstOrNull { it.id == id && !it.deleted } ?: return state
        if (rule.enabled == enabled && !(enabled && rule.grouped && rule.serverTriggered)) return state
        val invalidated = invalidateEvents(state, id)
        return invalidated.copy(rules = invalidated.rules.map {
            if (it.id == id) it.copy(enabled = enabled, version = it.version + 1, activationId = newActivation,
                syncState = "pending", lastError = "", monitoring = false, serverTriggered = false, consumedEventId = null, registeredAt = 0) else it
        })
    }
    fun delete(state: AlarmState, id: String, newActivation: String): AlarmState {
        val rule = state.rules.firstOrNull { it.id == id && !it.deleted } ?: return state
        val invalidated = invalidateEvents(state, id)
        return invalidated.copy(rules = invalidated.rules.map {
            if (it.id == rule.id) it.copy(enabled = false, deleted = true, version = it.version + 1,
                activationId = newActivation, syncState = "pending", monitoring = false, serverTriggered = false, consumedEventId = null, lastError = "", registeredAt = 0) else it
        })
    }
    private fun invalidateEvents(state: AlarmState, ruleId: String): AlarmState {
        val invalid = state.events.filter { it.event.ruleId == ruleId && !it.dismissed }
        return state.copy(events = state.events.map { if (it in invalid) it.copy(dismissed = true) else it },
            pendingAcks = (state.pendingAcks + invalid.filterNot { it.event.isLocalOnly }
                .map { PendingAck(it.event.eventId, "dismissed") }).distinct()).cancelNotices(ruleId)
    }
    /** Only the on-screen and notification stop actions enter here. Invalidation and re-pairing have no manual timestamp. */
    fun manualDismiss(state: AlarmState, at: Long, newActivation: () -> String): AlarmState {
        require(at > 0)
        val ids = state.ringing.map { it.eventId }.toSet()
        val next = dismissAll(state, newActivation)
        return next.copy(events = next.events.map { row ->
            if (row.event.eventId in ids && row.dismissedAt == null) row.copy(dismissedAt = at) else row
        })
    }

    fun dismissAll(state: AlarmState, newActivation: () -> String): AlarmState {
        var result = state
        val ringing = state.ringing
        ringing.filterNot { it.isLocalOnly }.forEach { event ->
            val rule = result.rules.firstOrNull { it.id == event.ruleId }
            if (rule != null && rule.enabled && rule.activationId == event.activationId) {
                result = setEnabled(result, rule.id, false, newActivation())
            }
        }
        return result.copy(events = result.events.map { if (!it.dismissed) it.copy(dismissed = true) else it },
            pendingAcks = (result.pendingAcks + ringing.filterNot { it.isLocalOnly }.map { PendingAck(it.eventId, "dismissed") }).distinct(),
            scheduledTestId = "", scheduledTestAt = 0)
    }
    fun accept(state: AlarmState, event: AlarmEvent, now: Long): EventDecision {
        if (event.isWatchdog || event.reservedForWatchdog) return EventDecision(state, false, "로컬 감시 알람 전용 식별자")
        fun reject(reason: String): EventDecision {
            // Known duplicate retains its existing ACK and terminal status. Other server events get a suppression receipt.
            val known = state.events.any { it.event.eventId == event.eventId }
            val next = if (known || event.isLocalTest) state else state.copy(pendingAcks =
                (state.pendingAcks + PendingAck(event.eventId, "suppressed")).distinct())
            return EventDecision(next.copy(diagnostic = reason), false, reason)
        }
        val known = state.events.firstOrNull { it.event.eventId == event.eventId }
        if (known != null) return reject(if (known.dismissed) "이미 해제한 이벤트" else "중복 이벤트")
        if (event.expiresAt <= now) return reject("수신 시 유효기간 만료")
        val lifetime = if (event.isTest) 60_000L else 300_000L
        if (now <= 0 || event.detectedAt <= 0 || event.marketEventTime <= 0 || event.detectedAt - now > 120_000 ||
            event.marketEventTime - event.detectedAt > 1_000 || event.expiresAt - event.detectedAt != lifetime)
            return reject("이벤트 시각 불일치")
        if (event.currency != "USD") return reject("지원하지 않는 통화")
        val meetsThreshold = try {
            require(Validation.symbol(event.symbol) == event.symbol)
            event.matchesThreshold()
        } catch (_: IllegalArgumentException) { return reject("이벤트 조건 또는 기준 체결 오류") }
        if (!event.isLocalTest) {
            val rule = state.rules.firstOrNull { it.id == event.ruleId } ?: return reject("없는 규칙")
            if (rule.deleted || !rule.enabled) return reject("삭제 또는 OFF 규칙")
            if (rule.version != event.ruleVersion || rule.activationId != event.activationId) return reject("옛 활성화 또는 규칙 버전")
            if (rule.consumedEventId != null && rule.consumedEventId != event.eventId) return reject("발동 이벤트 불일치")
            if (rule.symbol != event.symbol || !rule.matchesRow(event)) return reject("규칙 내용 불일치")
            // Delivery can race the first PUT response. Use server registration time whenever known.
            val observed = if (event.options?.anchor == "open_gap") event.evidence!!.openAt!! else
                event.referenceMarketEventTime ?: event.marketEventTime
            if (observed < rule.registeredAt || (event.evidence?.holdStartedAt ?: observed) < rule.registeredAt ||
                (event.evidence?.peerReferenceAt ?: observed) < rule.registeredAt ||
                (event.options?.volumeMultiple != null && event.marketEventTime - maxOf(rule.registeredAt, event.options.startAt ?: 0L) < 600_000))
                return reject("등록 전 체결")
            if (state.events.any { it.event.ruleId == event.ruleId && it.event.activationId == event.activationId }) return reject("이미 발동한 활성화")
        } else if (!event.isTest || event.condition.movement || event.options != null || event.conditionIndex != null) return reject("잘못된 로컬 시험")
        if (!meetsThreshold) return reject("설정 조건 미충족")
        val ordinary = event.options?.action == "notify"
        return EventDecision(state.copy(events = state.events + StoredEvent(event, dismissed = ordinary, receivedAt = now,
                notice = if (ordinary) NoticeState.Pending else null),
            pendingAcks = if (event.isLocalTest) state.pendingAcks else (state.pendingAcks + PendingAck(event.eventId, "received")).distinct(),
            diagnostic = if (event.isTest) "시험 이벤트 수신" else "${event.condition.title} 이벤트 수신"), true, "accepted")
    }
    fun canResumeKnownEvent(state: AlarmState, event: AlarmEvent): Boolean {
        if (event.options?.action != null || event.isLocalOnly || state.events.none { !it.dismissed && it.event == event }) return false
        val rule = state.rules.firstOrNull { it.id == event.ruleId } ?: return false
        return rule.enabled && !rule.deleted && rule.version == event.ruleVersion && rule.activationId == event.activationId
    }
    fun markSynced(state: AlarmState, id: String, version: Long, activationId: String, monitoring: Boolean, now: Long,
                   registeredAt: Long = 0): AlarmState =
        state.copy(rules = state.rules.map { if (it.id == id && it.version == version && it.activationId == activationId)
            it.copy(syncState = "synced", monitoring = monitoring && it.enabled && !it.deleted,
                lastSyncAt = now, lastError = "", registeredAt = registeredAt) else it })
    fun recordPlayback(state: AlarmState, now: Long): AlarmState = state.copy(
        events = state.events.map { if (!it.dismissed && it.playbackRequestedAt == 0L) it.copy(playbackRequestedAt = now) else it },
        pendingAcks = (state.pendingAcks + state.events.filter { !it.dismissed && !it.event.isLocalOnly && it.playbackRequestedAt == 0L }
            .map { PendingAck(it.event.eventId, "playback_requested") }).distinct())
    fun recordFailure(state: AlarmState, reason: String): AlarmState = state.copy(
        events = state.events.map { if (!it.dismissed) it.copy(lastFailure = reason) else it },
        pendingAcks = (state.pendingAcks + state.events.filter { !it.dismissed && !it.event.isLocalOnly }
            .map { PendingAck(it.event.eventId, "playback_failed") }).distinct(), diagnostic = reason)
}

object EventParser {
    private val common = setOf("event_id", "rule_id", "rule_version", "activation_id", "symbol", "currency",
        "trigger_price", "direction", "market_event_time", "detected_at", "expires_at", "is_test")
    private val movementFields = setOf("window_minutes", "change_percent", "reference_price", "reference_market_event_time")
    private val idPattern = Regex("[A-Za-z0-9_-]{1,128}")
    private val positiveInteger = Regex("[1-9][0-9]{0,18}")

    fun parse(data: Map<String, String>): AlarmEvent {
        fun text(key: String): String = data[key]?.takeIf { it.isNotBlank() && it.length <= 160 }
            ?: throw IllegalArgumentException("missing_or_invalid_$key")
        fun id(key: String) = text(key).also { require(idPattern.matches(it)) }
        fun number(key: String): Long = text(key).takeIf { positiveInteger.matches(it) }?.toLongOrNull()
            ?: throw IllegalArgumentException("invalid_$key")
        val direction = text("direction")
        val movement = direction == "rise" || direction == "fall"
        val extras = parseExtras(data)
        val options = extras.readOptions()
        val evidence = extras.readEvidence()
        val expected = if (!movement) setOf("target_price") else if (options?.anchor != null)
            movementFields - "window_minutes" else movementFields
        val index = if ("condition_index" in data) number("condition_index").also {
            require(it in 1L..MAX_CONDITIONS.toLong())
            require(options == null || options == RuleOptions(action = "notify"))
        }.toInt() else null
        require(data.keys == common + expected + extras.keys().asSequence().toSet() +
            (if (index == null) emptySet() else setOf("condition_index")))
        val isTest = when (text("is_test")) { "true" -> true; "false" -> false; else -> throw IllegalArgumentException("invalid_is_test") }
        val condition = AlarmCondition(direction, data["target_price"]?.also { require(Validation.price(it) == it) },
            data["window_minutes"]?.let(Validation::windowMinutes), data["change_percent"], options)
        val trigger = text("trigger_price").also { Validation.tradePrice(it) }
        val reference = data["reference_price"]?.also { Validation.tradePrice(it) }
        return AlarmEvent(id("event_id"), id("rule_id"), number("rule_version"), id("activation_id"),
            text("symbol"), condition.targetPrice, trigger, direction, number("market_event_time"), number("detected_at"),
            number("expires_at"), isTest, text("currency"), windowMinutes = condition.windowMinutes,
            changePercent = condition.changePercent, referencePrice = reference,
            referenceMarketEventTime = if (movement) number("reference_market_event_time") else null,
            options = options, evidence = evidence, conditionIndex = index).also {
                require(!it.reservedForWatchdog)
                it.checkExtras()
            }
    }
}
