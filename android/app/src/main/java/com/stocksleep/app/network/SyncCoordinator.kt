package com.stocksleep.app.network

import android.content.Context
import androidx.work.*
import com.stocksleep.app.BuildConfig
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.core.*
import com.stocksleep.app.data.AlarmRepository
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit

private const val RECOVERY = "pending_changes_only"
private val network by lazy { Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build() }

class SyncCoordinator(private val context: Context, private val repository: AlarmRepository) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val engine = SyncEngine(repository.syncStore, StockHttp, BuildConfig.FCM_CONFIGURED)
    private val pump = SyncPump(scope, engine)
    val status = engine.status.asStateFlow()
    val checkedAt = engine.checkedAt.asStateFlow()

    fun syncNow() {
        // Foreground refresh also recovers a post interrupted before its outcome was persisted.
        scope.launch {
            OrdinaryNotifications.retryPrices(context, repository)
            submit(full = true)
        }
    }
    internal fun changes() = submit(full = false)
    private fun submit(full: Boolean) {
        if (!repository.connection.value.configured || !repository.usable) {
            engine.checkedAt.value = 0
            engine.status.value = "서버 연결 필요"
            return
        }
        pump.request(full)
        // Schedule a durable fallback without delaying ACKs. In the same process a successful pass
        // leaves no dirty work. On cold restart the engine always reconciles against the PC.
        val request = OneTimeWorkRequestBuilder<SyncWorker>().setConstraints(network)
            .setInputData(workDataOf(RECOVERY to true)).setInitialDelay(15, TimeUnit.SECONDS)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS).build()
        WorkManager.getInstance(context).enqueueUniqueWork("stocksleep-sync", ExistingWorkPolicy.KEEP, request)
    }
    fun schedulePeriodic() {
        WorkManager.getInstance(context).enqueueUniquePeriodicWork("stocksleep-periodic-sync", ExistingPeriodicWorkPolicy.KEEP,
            PeriodicWorkRequestBuilder<SyncWorker>(15, TimeUnit.MINUTES).setConstraints(network).build())
    }
    suspend fun syncBlocking(): Boolean = pump.request(full = true, barrier = true).await()
    internal suspend fun scheduled(recovery: Boolean): Boolean {
        OrdinaryNotifications.retryPrices(context, repository)
        return pump.request(full = !recovery).await()
    }

    suspend fun searchInstruments(query: String): List<Instrument> = withContext(Dispatchers.IO) {
        val settings = repository.connection.value
        check(settings.configured) { "서버 연결을 먼저 설정해 주세요." }
        val raw = StockHttp.request(settings, "GET", "/v1/instruments?q=${part(query.trim())}", null)
        val array = if (raw.trim().startsWith("[")) JSONArray(raw) else JSONObject(raw).getJSONArray("instruments")
        (0 until array.length()).map { array.getJSONObject(it) }.map {
            Instrument(it.getString("symbol"), it.getString("name"), it.getString("exchange"), it.optString("currency", "USD"))
        }.filter { it.currency == "USD" }
    }
    internal suspend fun inspect(settings: ConnectionSettings, body: JSONObject? = null): JSONObject = withContext(Dispatchers.IO) {
        check(settings.configured && settings == repository.connection.value && repository.usable)
        if (body != null) require(body.length() == 1 && body.optJSONObject("night") != null)
        val raw = try {
            if (body == null) StockHttp.request(settings, "GET", "/health", null)
            else StockHttp.request(settings, "PUT", "/v1/devices/${part(settings.deviceId)}", body)
        } catch (e: ApiException) { throw NightError(e.code) }
        ensureActive()
        check(settings == repository.connection.value)
        JSONObject(raw)
    }

}

class SyncWorker(context: Context, params: WorkerParameters): CoroutineWorker(context, params) {
    override suspend fun doWork(): Result {
        val sync = (applicationContext as StockSleepApp).sync
        return if (sync.scheduled(inputData.getBoolean(RECOVERY, false))) Result.success() else Result.retry()
    }
}
