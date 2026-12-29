package com.stocksleep.app.data

import android.content.Context
import com.stocksleep.app.BuildConfig
import com.stocksleep.app.core.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.util.UUID

class AlarmRepository(context: Context) {
    private val store = SnapshotStore(context)
    private val journal = EvidenceJournal(context)
    val secureSettings = SecureSettings(context)
    private val ledger = AlarmSnapshots(store::read, store::write)
    val snapshot = ledger.snapshot
    val rules = ledger.rules
    val ringing = ledger.ringing
    private val _connection = MutableStateFlow(try { secureSettings.connection() } catch (_: Exception) { ConnectionSettings() })
    val connection: StateFlow<ConnectionSettings> = _connection.asStateFlow()
    internal val syncStore = SyncStore(this, ledger, { connection.value }, secureSettings::fcmToken)
    private val tokens = TokenUpdates(secureSettings::fcmToken, secureSettings::saveFcmToken)
    internal fun tokenRequest(): Long = tokens.request()
    @Synchronized internal fun acceptToken(token: String, request: Long? = null) {
        if (tokens.accept(token, request)) {
            syncStore.credentialsChanged()
            onMutation()
        }
    }
    var onMutation: () -> Unit = {}
    internal var onPairingChanged: () -> Unit = {}
    var onRingingChanged: () -> Unit = {}
    val usable: Boolean get() = ledger.usable

    @Synchronized private fun commit(proposed: AlarmState, syncNeeded: Boolean = true) {
        val wasRinging = ringing.value
        if (!ledger.replaceLocal(proposed, connection.value)) return
        if (wasRinging != ringing.value) onRingingChanged()
        if (syncNeeded) onMutation()
    }
    @Synchronized fun saveRule(existingId: String?, symbol: String, targetPrice: String?, direction: String, soundUri: String,
                               instrumentValidated: Boolean = false, windowMinutes: Int? = null, changePercent: String? = null): AlarmRule {
        val (next, rule) = AlarmStateMachine.save(snapshot.value, existingId, symbol, targetPrice, direction, soundUri, instrumentValidated,
            windowMinutes, changePercent)
        commit(next); observe("rule_saved", detail = "${rule.id} version=${rule.version} enabled=${rule.enabled}"); return rule
    }
    @Synchronized fun savePlan(plan: RulePlan): AlarmRule {
        val (next, rule) = plan.apply(snapshot.value)
        commit(next)
        observe("rule_saved", detail = "${rule.id} version=${rule.version} enabled=${rule.enabled} stages=${plan.stages.size} conditions=${1 + plan.additional.size}")
        return rule
    }
    @Synchronized fun setEnabled(id: String, enabled: Boolean) { val events = snapshot.value.ringing.filter { it.ruleId == id }; commit(AlarmStateMachine.setEnabled(snapshot.value, id, enabled, UUID.randomUUID().toString())); observe("rule_enabled_changed", events, "$id enabled=$enabled") }
    @Synchronized fun deleteRule(id: String) { val events = snapshot.value.ringing.filter { it.ruleId == id }; commit(AlarmStateMachine.delete(snapshot.value, id, UUID.randomUUID().toString())); observe("rule_deleted", events, id) }
    @Synchronized fun dismissAll() { val events = snapshot.value.ringing; commit(AlarmStateMachine.manualDismiss(snapshot.value, System.currentTimeMillis()) { UUID.randomUUID().toString() }, false); observe("dismissed_local", events) }
    @Synchronized fun saveConnection(settings: ConnectionSettings) {
        val validated = Validation.connection(settings, BuildConfig.DEBUG)
        if (validated == _connection.value) return
        // A new pairing never inherits an old server's activation or active playback.
        val current = snapshot.value
        val next = validated.stateForConnectionChange(_connection.value, current) { UUID.randomUUID().toString() }
        if (next !== current) commit(next, syncNeeded = false)
        secureSettings.saveConnection(validated)
        if (!validated.samePairingAs(_connection.value)) onPairingChanged()
        _connection.value = validated
        syncStore.credentialsChanged()
        onMutation()
    }
    @Synchronized fun accept(event: AlarmEvent, now: Long = System.currentTimeMillis()): EventDecision {
        val result = AlarmStateMachine.accept(snapshot.value, event, now)
        val state = if (!result.accepted || event.isLocalOnly) result.state else result.state.copy(
            rules = result.state.rules.map {
                if (it.id == event.ruleId && it.activationId == event.activationId)
                    it.copy(serverTriggered = true, monitoring = false, consumedEventId = if (it.grouped) event.eventId else null) else it
            }
        )
        commit(state, false); observe(if (result.accepted) "received_accepted" else "received_suppressed", listOf(event), result.reason); return result.copy(state = snapshot.value)
    }
    /** Only the local health monitor can originate this event. No market rule or server ACK is involved. */
    @Synchronized fun recordWatchdog(event: AlarmEvent): Boolean {
        event.checkWatchdog()
        val state = snapshot.value
        if (state.events.any { it.event.eventId == event.eventId }) return false
        commit(state.copy(events = state.events + StoredEvent(event, receivedAt = System.currentTimeMillis())), false)
        observe("watchdog_alarm_received", listOf(event))
        return true
    }

    /** Serialize the local post and outcome with OFF, edits and FCM redelivery. No network operation here. */
    @Synchronized internal fun postNotice(event: AlarmEvent, post: (AlarmEvent) -> Boolean) {
        val state = snapshot.value
        val current = state.noticeFor(event, System.currentTimeMillis()) ?: return
        val outcome = when (current) {
            NoticeState.Pending, NoticeState.Blocked -> {
                val posted = try { post(event) } catch (_: Exception) { false }
                if (posted) NoticeState.Posted else NoticeState.Blocked
            }
            else -> current
        }
        val previous = state.events.first { it.event == event }
        if (previous.notice == outcome) return
        val reason = when (outcome) {
            NoticeState.Blocked -> "일반 알림 게시 실패 · 알림 허용과 주가 일반 알림 채널을 확인해 주세요."
            NoticeState.Expired -> "일반 알림 게시 전 유효기간 만료"
            else -> ""
        }
        val diagnostic = if (outcome == NoticeState.Posted) "일반 알림 게시 요청 완료 · 실제 표시 여부 미확인"
            else reason.ifBlank { state.diagnostic }
        commit(state.copy(events = state.events.map { if (it === previous) it.copy(notice = outcome, lastFailure = reason) else it },
            diagnostic = diagnostic), syncNeeded = false)
        observe("price_notice_" + outcome.name.lowercase(), listOf(event), reason)
    }

    @Synchronized fun playbackRequested() { commit(AlarmStateMachine.recordPlayback(snapshot.value, System.currentTimeMillis())); observe("playback_requested", snapshot.value.ringing) }
    @Synchronized fun audioStarted() { commit(snapshot.value.copy(events = snapshot.value.events.map {
        if (!it.dismissed) it.copy(audioStartedAt = it.audioStartedAt.takeIf { at -> at > 0 } ?: System.currentTimeMillis(), lastFailure = "") else it
    }, diagnostic = "오디오 재생 시작 API 확인 · 실제 청취는 별도 확인"), false); observe("audio_start_api_succeeded", snapshot.value.ringing, "does_not_prove_audibility") }
    @Synchronized fun playbackFailed(reason: String) { commit(AlarmStateMachine.recordFailure(snapshot.value, reason)); observe("playback_failed", snapshot.value.ringing, reason) }
    @Synchronized fun diagnostic(reason: String) { commit(snapshot.value.copy(diagnostic = reason), false) }
    @Synchronized fun confirmSoundHeard() { commit(snapshot.value.copy(lastSoundConfirmedAt = System.currentTimeMillis()), false); observe("user_confirmed_hearing", detail = "explicit_ui_attestation") }
    @Synchronized fun scheduleTest(id: String, at: Long, sound: String) { commit(snapshot.value.copy(scheduledTestId = id, scheduledTestAt = at, scheduledTestSound = sound), false) }
    @Synchronized fun cancelTest() { commit(snapshot.value.copy(scheduledTestId = "", scheduledTestAt = 0), false) }
    @Synchronized fun receiveLocalTest(id: String): Boolean {
        val current = snapshot.value
        if (id.isBlank() || current.scheduledTestId != id) return false
        val now = System.currentTimeMillis()
        val event = AlarmEvent("local-$id", "__local_test__", 1, id, "LOCAL", "1", "1", "lte", now, now, now + 60_000, isTest = true, isLocalTest = true)
        val decision = AlarmStateMachine.accept(current.copy(scheduledTestId = "", scheduledTestAt = 0), event, now)
        commit(decision.state, false); observe("local_test_received", listOf(event), decision.reason); return decision.accepted
    }
    fun soundFor(event: AlarmEvent): String = when {
        event.isLocalTest -> snapshot.value.scheduledTestSound
        event.isWatchdog -> ""
        else -> snapshot.value.rules.firstOrNull { it.id == event.ruleId }?.soundUri.orEmpty()
    }
    @Synchronized fun observe(stage: String, events: List<AlarmEvent> = snapshot.value.ringing, detail: String = "") {
        if (!journal.append(stage, events, detail) && usable) commit(snapshot.value.copy(diagnostic = "알람 관찰 로그 저장 실패 · 해당 실행 증거 불완전"), false)
    }
}
