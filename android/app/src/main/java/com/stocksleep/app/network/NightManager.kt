package com.stocksleep.app.network

import android.content.Context
import androidx.core.content.edit
import androidx.work.*
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.alarm.AlarmService
import com.stocksleep.app.core.*
import com.stocksleep.app.data.AlarmRepository
import kotlinx.coroutines.*
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.TimeUnit

internal class NightError(val code: Int) : Exception()
internal fun nightError(error: Throwable): String = when (error) {
    is WatchError -> error.reason
    is NightError -> when (error.code) {
        401, 403 -> "서버 연결 설정과 기기 인증을 확인해 주세요."
        404 -> "관측 기록이 없거나 요청이 만료됐어요. 새로 확인해 주세요."
        409 -> "다른 세션이나 변경이 있어요. 최신 상태를 확인해 주세요."
        422, 400 -> "PC의 지원 버전과 입력 조건을 확인해 주세요."
        503, 504 -> "PC 응답이 없어요. PC 실행과 연결을 확인해 주세요."
        else -> "PC 요청이 처리되지 않았어요. 다시 확인해 주세요."
    }
    is java.net.SocketTimeoutException, is TimeoutCancellationException -> "응답이 늦어요. 상태를 다시 확인해 주세요."
    is java.io.IOException -> "네트워크 연결을 확인해 주세요."
    else -> "결과를 확인할 수 없어요. 연결과 PC 버전을 확인해 주세요."
}

internal enum class Outage(val text: String) {
    Pc("PC 연결 끊김이 반복 확인됐어요. PC 전원과 StockSleep 실행 상태를 확인해 주세요."),
    Feed("정규장 중 시세 연결 끊김이 반복 확인됐어요. PC의 시세 연결을 확인해 주세요.")
}

internal fun NightHealth?.outage(symbols: Set<String>, now: Long): Outage? {
    if (this == null || symbols.isEmpty()) return null
    // A disconnected phone or failed relay request is not evidence that the PC is down.
    if (pcOnline == false) return Outage.Pc
    if (pcOnline != true || test != false || session != "regular_open" || checked == null ||
        now - checked !in -15_000L..60_000L || transport != false) return null
    return if (this.symbols.any { it.symbol in symbols && it.state == "transport_disconnected" }) Outage.Feed else null
}

internal data class LossState(val kind: Outage? = null, val since: Long = 0, val last: Long = 0, val warned: Boolean = false) {
    fun observe(next: Outage?, now: Long): LossState = when {
        next == null -> LossState()
        next != kind || now < last || now - last > 90 * 60_000L -> LossState(next, now, now)
        else -> copy(last = now)
    }
    val due get() = kind != null && !warned && last - since >= 60_000L
}

internal fun activeSymbols(rules: List<AlarmRule>, now: Long, includeFuture: Boolean = false): Set<String> =
    rules.filter { !it.deleted && it.enabled && !it.serverTriggered &&
        (it.options?.endAt ?: Long.MAX_VALUE) > now &&
        (includeFuture || (it.options?.startAt ?: 0L) <= now) }
        .flatMap { listOfNotNull(it.symbol, it.options?.peerSymbol) }.toSet()

internal suspend fun runSimulation(plan: RulePlan, wait: suspend () -> Unit = { delay(2100) },
                                   send: suspend (JSONObject) -> JSONObject): List<Simulation> {
    return plan.stages.map { condition ->
        var result = send(nightBody("simulate", symbol = plan.symbol, condition = condition, conditions = plan.rows))
        val job = if (result.opt("pending") == true) result.textOrNull("job_id") else null
        while (result.opt("pending") == true) {
            require(!job.isNullOrBlank() && result.textOrNull("job_id") == job)
            wait()
            result = send(nightBody("result", job))
        }
        Simulation.parse(result, plan.symbol, plan.rows.size)
    }
}

internal class NightManager(
    private val app: Context, private val repository: AlarmRepository, private val sync: SyncCoordinator
) {
    private val prefs = app.getSharedPreferences("night-session-v1", Context.MODE_PRIVATE)
    private val gate = Mutex()
    private val watchdog = NightWatch(app, repository) { lastId }
    val watch get() = watchdog.view()
    fun heartbeat(data: Map<String, String>) = watchdog.refresh(data)
    fun refreshWatch(fired: Boolean = false, restore: Boolean = false) =
        watchdog.refresh(fired = fired, restore = restore)
    private val workName = "stocksleep-night-health"
    val optedIn get() = prefs.getBoolean("alerts", false)
    val pendingStart get() = prefs.getString("pending", null)
    val lastId get() = prefs.getString("active", null)
    val end get() = prefs.getLong("end", 0)
    val lastCheck get() = prefs.getLong("lastCheck", 0)
    val lastObservation get() = prefs.getString("observation", null)
    private fun pairing() = repository.connection.value.also { check(it.configured) }

    fun reset() {
        watchdog.clear()
        prefs.edit(commit = true) { clear() }
        WorkManager.getInstance(app).cancelUniqueWork(workName)
    }
    fun alerts(enabled: Boolean) {
        prefs.edit { putBoolean("alerts", enabled); remove("kind"); remove("warned") }
        refreshWork()
    }
    private fun refreshWork() {
        val wm = WorkManager.getInstance(app)
        if (!optedIn || end <= System.currentTimeMillis() || lastId == null ||
            !Validation.isSitesServerUrl(repository.connection.value.serverUrl)) {
            wm.cancelUniqueWork(workName)
            return
        }
        val request = PeriodicWorkRequestBuilder<NightHealthWorker>(15, TimeUnit.MINUTES)
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()).build()
        wm.enqueueUniquePeriodicWork(workName, ExistingPeriodicWorkPolicy.KEEP, request)
    }

    private fun rememberSession(connection: ConnectionSettings, session: Session) = synchronized(repository) {
        check(connection == repository.connection.value)
        val id = session.id?.takeIf { session.live(System.currentTimeMillis()) && !session.test }
        if (id != lastId) watchdog.clear()
        prefs.edit(commit = true) {
            if (lastId != id) {
                remove("kind"); remove("warned"); remove("lastCheck"); remove("observation")
            }
            if (session.id == pendingStart || session.active) remove("pending")
            putString("active", id)
            putLong("end", if (id == null) 0L else session.end!!)
        }
        refreshWork()
    }

    suspend fun health() = NightHealth.parse(sync.inspect(pairing()))
    suspend fun setWatch(minutes: Int?) = withContext(Dispatchers.IO) {
        if (minutes == null) {
            // A slow status poll may hold the session gate. Cancel locally first.
            val (old, settings) = synchronized(repository) { watchdog.clear() to repository.connection.value }
            if (old != null) try {
                sync.inspect(settings, watchRequest(old.session, old.watch, false))
            } catch (e: CancellationException) { throw e }
            catch (_: Exception) { throw WatchError("폰에서 경보를 껐어요. PC의 신호 중단은 확인하지 못했어요.") }
            return@withContext
        }
        gate.withLock {
            require(minutes in watchMinutes)
            watchdog.checkReady()
            val settings = pairing()
            val id = lastId ?: throw WatchError("먼저 실제 취침 기록을 시작해 주세요.")
            if (!sync.syncBlocking()) throw WatchError("동기화를 완료하지 못해 경보를 예약하지 않았어요.")
            val watchId = UUID.randomUUID().toString()
            val reply = try {
                sync.inspect(settings, watchRequest(id, watchId, true))
            } catch (e: NightError) {
                if (e.code == 409) throw WatchError("실제 PC의 발송 준비와 정규장에 켜지는 기상 알람을 확인해 주세요.")
                throw e
            }
            try {
                synchronized(repository) {
                    check(settings == pairing() && lastId == id)
                    watchdog.arm(reply, id, watchId, minutes, end)
                }
            } catch (e: Exception) {
                if (watchdog.view().plan?.watch == watchId) watchdog.clear()
                runCatching { sync.inspect(settings, watchRequest(id, watchId, false)) }
                throw e
            }
        }
    }
    suspend fun session(op: String = "status", stopId: String? = null): Session = withContext(Dispatchers.IO) {
        gate.withLock { changeOrReadSession(op, stopId) }
    }

    private suspend fun changeOrReadSession(op: String, stopId: String?): Session {
        val settings = pairing()
        val id = when (op) {
            "start" -> {
                check(sync.syncBlocking())
                currentCoroutineContext().ensureActive()
                check(settings == pairing() && activeSymbols(repository.snapshot.value.rules, System.currentTimeMillis(), true).isNotEmpty())
                val candidate = pendingStart ?: UUID.randomUUID().toString()
                synchronized(repository) {
                    check(settings == pairing())
                    check(prefs.edit().putString("pending", candidate).commit())
                }
                candidate
            }
            "stop" -> requireNotNull(stopId)
            "status" -> null
            else -> error("unknown_operation")
        }
        val result = Session.parse(sync.inspect(settings, nightBody(op, id)), id)
        require(op != "stop" || !result.active)
        rememberSession(settings, result)
        return result
    }

    suspend fun report(): MorningReport = MorningReport.parse(sync.inspect(pairing(), nightBody("report")))
    suspend fun context(event: AlarmEvent): PriceContext {
        check(repository.snapshot.value.canInspect(event) && AlarmService.isAudioPlaying())
        val json = sync.inspect(pairing(), nightBody("context", event.eventId))
        check(repository.snapshot.value.ringing.contains(event))
        return PriceContext.parse(json, event)
    }
    suspend fun filings(event: AlarmEvent): Filings {
        check(repository.snapshot.value.canInspect(event) && AlarmService.isAudioPlaying())
        val result = sync.inspect(pairing(), nightBody("filings", event.eventId))
        check(repository.snapshot.value.canInspect(event) && AlarmService.isAudioPlaying())
        return Filings.parse(result, event)
    }

    suspend fun simulate(plan: RulePlan): List<Simulation> {
        val settings = pairing()
        return withTimeout(180_000L) { runSimulation(plan) { body -> sync.inspect(settings, body) } }
    }

    suspend fun inspectLoss() {
        val id = lastId
        val settings = repository.connection.value
        if (id == null || !optedIn || end <= System.currentTimeMillis() || !settings.configured ||
            !Validation.isSitesServerUrl(settings.serverUrl)) { refreshWork(); return }
        val report = try { NightHealth.parse(sync.inspect(settings)) }
            catch (e: CancellationException) { throw e } catch (_: Exception) { null }
        val now = System.currentTimeMillis()
        val kind = report.outage(activeSymbols(repository.snapshot.value.rules, now), now)
        synchronized(repository) {
            if (lastId != id || !optedIn || now >= end || settings != repository.connection.value) return
            val last = LossState(prefs.getString("kind", null)?.let { name -> Outage.entries.find { it.name == name } },
                prefs.getLong("since", 0), prefs.getLong("lastCheck", 0), prefs.getBoolean("warned", false))
            val next = last.observe(kind, now)
            val posted = next.due && OrdinaryNotifications.loss(app, id, requireNotNull(next.kind).text)
            prefs.edit(commit = true) {
                putString("kind", next.kind?.name)
                putLong("since", next.since)
                putLong("lastCheck", now)
                putBoolean("warned", next.warned || posted)
                putString("observation", when {
                    report == null -> "중계 응답 미확인"
                    next.kind == Outage.Pc -> "PC 연결 끊김"
                    next.kind == Outage.Feed -> "시세 연결 끊김"
                    else -> "지속 장애 미확인"
                })
            }
        }
    }
}

class NightHealthWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result {
        (applicationContext as StockSleepApp).night.inspectLoss()
        return Result.success()
    }
}
