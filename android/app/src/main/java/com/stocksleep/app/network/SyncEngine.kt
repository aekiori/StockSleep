package com.stocksleep.app.network

import com.stocksleep.app.core.*
import com.stocksleep.app.data.*
import kotlinx.coroutines.flow.MutableStateFlow
import org.json.JSONObject
import java.io.IOException

/** Called by one SyncPump at a time. No repository lock is held during network I/O. */
internal class SyncEngine(
    private val store: SyncStore, private val http: SyncTransport, private val configured: Boolean,
    private val now: () -> Long = System::currentTimeMillis
) {
    val status = MutableStateFlow("서버 연결 필요")
    val checkedAt = MutableStateFlow(0L)
    private var registeredEpoch = -1L
    private var registeredAt = 0L
    private var verifiedEpoch = -1L
    private var lastAudit = 0L

    fun pending(): Boolean {
        val account = store.account() ?: return false
        val state = store.state
        return verifiedEpoch != account.epoch || state.rules.any { it.syncState != "synced" } ||
            state.sendableAcks(account.settings, now()).isNotEmpty()
    }

    fun run(force: Boolean): Boolean {
        val account = store.account()
        if (account == null) {
            checkedAt.value = 0
            status.value = "서버 연결 필요"
            return true
        }
        val full = force || verifiedEpoch != account.epoch || now() - lastAudit !in 0..90_000L
        val batch = Pass(account)
        if (!full && !pending()) return true
        val verify = full || store.state.rules.any { it.syncState != "synced" }
        if (verify) status.value = "서버 확인 중"
        val ok = try {
            batch.exchange(full, verify)
        } catch (failure: Exception) {
            checkedAt.value = 0
            status.value = safeError(failure)
            false
        }
        if (!store.current(account)) {
            checkedAt.value = 0
            status.value = "서버 확인 중"
            verifiedEpoch = -1
            return false
        }
        if (ok) {
            verifiedEpoch = account.epoch
            if (full) lastAudit = batch.started
        } else verifiedEpoch = -1
        return ok
    }

    private inner class Pass(private val account: SyncAccount) {
        val started = now()
        private val settings = account.settings
        private val changes = mutableMapOf<String, RuleChange>()
        private val receipts = mutableMapOf<AlarmRule, Pair<Long, RuleReceipt>>()
        private val acks = AckQueue(account, store, now) { ack ->
            JSONObject(request("POST", "/v1/events/${part(ack.eventId)}/ack", JSONObject().put("stage", ack.stage)))
        }
        private fun request(method: String, path: String, body: JSONObject? = null): String {
            check(store.current(account))
            val raw = http.request(settings, method, path, body)
            check(store.current(account))
            return raw
        }

        private fun register(token: String) {
            val raw = request("PUT", "/v1/devices/${part(settings.deviceId)}", JSONObject().put("fcm_token", token))
            val reply = JSONObject(raw)
            check(reply.opt("device_id") == settings.deviceId && reply.opt("registered") == true &&
                reply.opt("fcm_registered") == token.isNotBlank())
            registeredEpoch = account.epoch
            registeredAt = now()
        }

        private fun put(row: AlarmRule, source: List<AlarmRule>) {
            acks.drain()
            // An earlier network call may have allowed a user edit, OFF or delete.
            if (store.state.rules !== source && store.state.rules.none { it.id == row.id && it.version == row.version && it.activationId == row.activationId }) return
            try {
                val at = now()
                val result = JSONObject(request("PUT", "/v1/rules/${part(row.id)}", ruleBody(row)))
                receipts[row] = at to ruleReceipt(row, result)
            } catch (e: Exception) {
                changes[row.id] = RuleChange(row, error = safeError(e))
                if (e is IOException || (e is ApiException && e.code in listOf(401, 403, 503, 504))) throw e
            }
        }

        private fun compare(rows: List<AlarmRule>, index: Map<String, ObservedRule>, health: SyncHealth?) {
            for (row in rows) {
                val remote = index[row.id]
                try {
                    // Never resurrect a consumed activation or silently re-arm a deleted/missing server record.
                    if (remote == null) {
                        changes[row.id] = RuleChange(row, error = "서버에 규칙이 없어요. 알람을 다시 확인해 주세요.")
                        continue
                    }
                    val receipt = listReceipt(row, remote.body, health)
                    check(!row.serverTriggered || receipt.triggered)
                    receipts[row] = remote.requestedAt to receipt
                } catch (_: Exception) {
                    changes[row.id] = RuleChange(row, error = "서버 규칙 버전 또는 조건 불일치 · 확인 필요")
                }
            }
        }

        fun exchange(full: Boolean, verify: Boolean): Boolean {
            var health: SyncHealth? = null
            var failure: Exception? = null
            var hasToken = false
            try {
                acks.drain()
                if (verify) {
                    val token = store.token(account)
                    hasToken = token.isNotBlank()
                    if (registeredEpoch != account.epoch || started - registeredAt !in 0 until 900_000L) register(token)
                    val rows = store.state.rules
                    val (dirty, clean) = rows.partition {
                        it.syncState == "pending" || (it.syncState == "error" && it.registeredAt == 0L && !it.serverTriggered)
                    }
                    dirty.sortedBy { it.enabled && !it.deleted }.forEach { put(it, rows) }
                    val read = if (full) clean else clean.filter { it.syncState != "synced" }
                    val index = readRuleIndex(read.map { it.id }, now, acks::drain,
                        getAll = { request("GET", "/v1/rules") },
                        getBatch = { body -> request("PUT", "/v1/devices/${part(settings.deviceId)}", body) })
                    // An older server backup must not leave a retired alarm armed. Only replay the
                    // latest OFF/tombstone intent, never silently recreate an active generation.
                    val compareRows = read.filterNot { row ->
                        val remote = index[row.id]?.body
                        val repair = !row.enabled && !row.serverTriggered && (remote == null ||
                            runCatching { remote.int64("version")?.let { it in 1 until row.version } == true }.getOrDefault(false))
                        if (repair) put(row.copy(registeredAt = 0L), rows)
                        repair
                    }
                    acks.drain()
                    health = inspectHealth()
                    compare(compareRows, index, health)
                    if (hasToken && !health.registered) registeredEpoch = -1
                }
                acks.drain()
            } catch (e: Exception) {
                failure = e
                if (e is ApiException && e.code in listOf(503, 504) && Validation.isSitesServerUrl(settings.serverUrl)) {
                    health = runCatching { inspectHealth() }.getOrNull()
                }
            }
            // Even if /health fails, keep exact delivered ACKs and confirmed PUTs without claiming monitoring.
            for ((row, pair) in receipts) {
                changes[row.id] = pair.second.change(row, pair.first, health.takeIf { failure == null }, configured && hasToken)
            }
            // An edit-only pass reads health but may not GET unrelated clean rows. A newly
            // reported gap must also revoke those positives without advancing their sync time.
            val observed = health
            if (observed?.freshSymbols != null) for (row in store.state.rules) {
                if (row.syncState == "synced" && row.monitoring && row.id !in changes && !observed.allows(row)) {
                    changes[row.id] = RuleChange(row, row.lastSyncAt, row.registeredAt, monitoring = false)
                }
            }
            if (!store.merge(account, changes, acks.delivered)) return false
            if (!verify && !acks.retry && failure == null) return true
            val ok = failure == null && changes.values.none { it.error != null } && !acks.retry &&
                health != null && health.checkedAt > 0 && health.online != false &&
                (!Validation.isSitesServerUrl(settings.serverUrl) || health.online == true)
            checkedAt.value = if (failure == null) health?.checkedAt ?: 0 else 0
            val recordOnly = recordOnlyAt(store.state.rules, now())
            status.value = when {
                health?.online == false -> connectionHealthStatus(false, configured, false, false, false)
                failure != null -> safeError(failure)
                else -> connectionHealthStatus(ok, configured, hasToken && health?.registered == true,
                    health?.feed == true && (health.delivery || recordOnly), health?.online, recordOnly)
            }
            return ok
        }

        private fun inspectHealth(): SyncHealth = SyncHealth.parse(JSONObject(request("GET", "/health")), now(),
            Validation.isSitesServerUrl(settings.serverUrl))
    }
}
