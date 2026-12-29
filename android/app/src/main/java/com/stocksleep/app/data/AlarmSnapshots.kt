package com.stocksleep.app.data

import com.stocksleep.app.core.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow

/** One writer under the repository lock. Publish only after the atomic file succeeds. */
internal class AlarmSnapshots(load: () -> AlarmState, private val write: (AlarmState) -> Unit) {
    private var loadError = ""
    private val initial = try { load() } catch (_: Exception) {
        loadError = "로컬 저장을 읽지 못했어요. 기존 파일을 보존하고 알람 시작을 차단했어요."
        AlarmState(diagnostic = loadError)
    }
    private val current = MutableStateFlow(initial)
    private val visible = MutableStateFlow(initial.rules.filterNot { it.deleted })
    private val audible = MutableStateFlow(initial.ringing)
    val snapshot = current.asStateFlow()
    val rules = visible.asStateFlow()
    val ringing = audible.asStateFlow()
    val usable get() = loadError.isBlank()

    fun replaceLocal(proposed: AlarmState, pairing: ConnectionSettings): Boolean {
        val prior = current.value.pendingAcks
        if (proposed.pendingAcks === prior || proposed.pendingAcks.isEmpty() || !pairing.configured) return replace(proposed)
        // Never attach an old, unscoped legacy ACK to whichever PC happens to be paired today.
        val existing = prior.toHashSet()
        val bound = proposed.pendingAcks.map {
            if (it.serverUrl.isBlank() && it.deviceId.isBlank() && it !in existing)
                it.copy(serverUrl = pairing.serverUrl, deviceId = pairing.deviceId)
            else it
        }.distinct()
        return replace(proposed.copy(pendingAcks = bound))
    }

    fun replace(next: AlarmState): Boolean {
        check(usable) { loadError }
        val prior = current.value
        if (prior == next) return false
        write(next)
        current.value = next
        if (prior.rules != next.rules) visible.value = next.rules.filterNot { it.deleted }
        if (prior.events != next.events) audible.value = next.ringing
        return true
    }
}

internal data class SyncAccount(val settings: ConnectionSettings, val epoch: Long)
internal data class RuleChange(
    val source: AlarmRule, val confirmedAt: Long = 0, val registeredAt: Long = 0, val monitoring: Boolean = false,
    val validated: Boolean = false, val triggered: Boolean = false, val error: String? = null,
    val consumedEventId: String? = null
)

internal fun PendingAck.belongsTo(settings: ConnectionSettings) =
    serverUrl == settings.serverUrl && deviceId == settings.deviceId && serverUrl.isNotBlank()

/** Apply receipts to the latest snapshot, never to a copy captured before HTTP. */
internal class SyncStore(
    private val lock: Any, private val ledger: AlarmSnapshots, private val settings: () -> ConnectionSettings,
    private val readToken: () -> String
) {
    private var epoch = 0L
    val state get() = ledger.snapshot.value
    fun credentialsChanged() = synchronized(lock) { ++epoch }
    fun account() = synchronized(lock) { SyncAccount(settings(), epoch).takeIf { ledger.usable && it.settings.configured } }
    fun current(account: SyncAccount) = synchronized(lock) {
        ledger.usable && account.epoch == epoch && account.settings == settings()
    }
    fun token(account: SyncAccount) = synchronized(lock) { check(current(account)); readToken() }

    fun merge(account: SyncAccount, rules: Map<String, RuleChange>, delivered: Set<PendingAck>): Boolean = synchronized(lock) {
        if (!current(account)) return false
        if (rules.isEmpty() && delivered.isEmpty()) return true
        val latest = state
        val hits = if (rules.isEmpty()) emptySet() else latest.events.asSequence().filterNot { it.event.isLocalTest }
            .map { it.event.ruleId to it.event.activationId }.toHashSet()
        val merged = if (rules.isEmpty()) latest.rules else latest.rules.map { row ->
            val reply = rules[row.id] ?: return@map row
            val sent = reply.source
            if (sent.version != row.version || sent.activationId != row.activationId || sent.id != row.id) return@map row
            if (reply.error != null) {
                // A legacy synchronized activation can lack registeredAt. A readback conflict
                // must never turn it into a new write on the next retry.
                val readOnly = row.enabled && row.registeredAt == 0L &&
                    (row.syncState == "synced" || row.syncState == "readback_error")
                return@map row.copy(syncState = if (readOnly) "readback_error" else "error",
                    lastError = reply.error, monitoring = false)
            }
            // A push can win the race with PUT/GET. A stale positive response must not undo a consumed activation.
            val consumed = row.serverTriggered || reply.triggered || (row.id to row.activationId) in hits
            row.copy(syncState = "synced", lastError = "", lastSyncAt = reply.confirmedAt,
                registeredAt = reply.registeredAt, instrumentValidated = row.instrumentValidated || reply.validated,
                serverTriggered = consumed, consumedEventId = row.consumedEventId ?: reply.consumedEventId,
                monitoring = reply.monitoring && !consumed && row.enabled && !row.deleted)
        }
        ledger.replace(latest.copy(rules = merged, pendingAcks = latest.pendingAcks.filterNot {
            it in delivered && it.belongsTo(account.settings)
        }))
        true
    }
}

/** An older Firebase getToken callback must never overwrite a newer onNewToken result. */
internal class TokenUpdates(private val read: () -> String, private val save: (String) -> Unit) {
    private var generation = 0L
    @Synchronized fun request(): Long = ++generation
    @Synchronized fun accept(token: String, request: Long? = null): Boolean {
        if (request != null && generation != request) return false
        generation++
        if (token.isBlank() || token == read()) return false
        save(token)
        return true
    }
}
