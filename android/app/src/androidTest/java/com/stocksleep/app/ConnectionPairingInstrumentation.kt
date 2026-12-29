package com.stocksleep.app

import android.app.Activity
import android.app.Application
import android.app.Instrumentation
import android.content.pm.ApplicationInfo
import android.os.Bundle
import com.stocksleep.app.core.ConnectionSettings
import com.stocksleep.app.core.Validation
import com.stocksleep.app.core.AlarmState
import com.stocksleep.app.data.AlarmRepository
import com.stocksleep.app.repair.RepairChecks
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream

/** One-shot debug pairing helper. Its input is a private file, never instrumentation arguments. */
class ConnectionPairingInstrumentation : Instrumentation() {
    private var mode: String? = null
    private var expectedDigest = ""
    private lateinit var expected: ConnectionSettings
    private lateinit var original: AlarmState
    private lateinit var runningApp: StockSleepApp
    private var observed: AlarmState? = null
    private var startupRequested = false
    private var digestVerified = false
    private var readback = false
    private var syncVerified = false
    private var preserved = false
    private var pcOffline = false
    private var localTokenPresent = false

    override fun onCreate(arguments: Bundle?) {
        mode = arguments?.getString("mode")
        expectedDigest = arguments?.getString("snapshot_sha256").orEmpty()
        super.onCreate(arguments)
        // Start the worker only after the preflight and normal Application initialization.
    }

    override fun callApplicationOnCreate(app: Application) {
        // ActivityThread is still handling bindApplication on the main thread. A queued boot
        // broadcast must never observe a partially initialized StockSleepApp.
        try {
            check(android.os.Looper.myLooper() == android.os.Looper.getMainLooper())
            check(app is StockSleepApp && BuildConfig.DEBUG && targetContext.packageName == "com.stocksleep.app")
            check(targetContext.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0)
            check(targetContext.packageManager.getPackageInfo(targetContext.packageName, 0).longVersionCode == 2L)
            val dir = targetContext.filesDir
            original = RepairChecks.beforeApplication(mode, dir, expectedDigest) {
                expected = consumePairingInput(File(dir, INPUT_NAME))
                // Missing pairing data must not cause the repository to invent a new local identity.
                check(targetContext.getSharedPreferences("pairing_encrypted", android.content.Context.MODE_PRIVATE)
                    .contains("ciphertext"))
                val fresh = AlarmRepository(targetContext)
                val state = fresh.snapshot.value
                observed = state
                readback = fresh.usable && fresh.connection.value == expected &&
                    fresh.secureSettings.connection() == expected
                check(readback)
                state
            }
            digestVerified = true
            startupRequested = true
            super.callApplicationOnCreate(app)
            runningApp = app
            checkCurrent(app.repository)
            start()
        } catch (_: Throwable) {
            // Never queue a worker or dispatch an uninitialized app after a failed preflight.
            // finish reports only fixed metadata. Stop our own instrumentation process if it
            // outlives that synchronous report, before Android can dispatch pending receivers.
            try { report(false) } finally { android.os.Process.killProcess(android.os.Process.myPid()) }
        }
    }

    private fun checkCurrent(repo: AlarmRepository) {
        val current = repo.snapshot.value
        observed = current
        readback = repo.usable && repo.connection.value == expected && repo.secureSettings.connection() == expected
        check(readback && RepairChecks.sameContent(original, current))
    }

    override fun onStart() {
        var success = false
        try {
            waitForIdleSync()
            val repo = runningApp.repository
            val sync = runningApp.sync
            checkCurrent(repo)
            val startedAt = System.currentTimeMillis()
            val synced = runBlocking {
                withTimeout(SYNC_TIMEOUT_MS) { withContext(Dispatchers.IO) { sync.syncBlocking() } }
            }
            synchronized(repo) {
                checkCurrent(repo)
                val after = repo.snapshot.value
                pcOffline = sync.status.value == "Sites 연결됨 · PC 연결 필요"
                syncVerified = synced && sync.checkedAt.value >= startedAt && !pcOffline &&
                    after.rules.all { it.lastSyncAt >= startedAt }
                localTokenPresent = repo.secureSettings.fcmToken().isNotBlank()
                // Reopen the production store while holding its single writer's lock.
                val reopened = com.stocksleep.app.data.SnapshotStore(targetContext).read()
                preserved = reopened == after && RepairChecks.preservedAfterSync(original, reopened)
                success = digestVerified && readback && syncVerified && preserved
            }
        } catch (_: Throwable) {
            // Never print a payload, connection value, URL or exception.
            success = false
        } finally {
            report(success)
        }
    }

    private fun report(success: Boolean) {
        val inputDeleted = runCatching {
            val input = File(targetContext.filesDir, INPUT_NAME)
            !input.exists() || (input.isFile && input.delete())
        }.getOrDefault(false)
        val ok = success && inputDeleted
        val current = observed
        val metadata = JSONObject()
            .put("success", ok).put("pairing_applied", false)
            .put("readback_matches", readback).put("sync_verified", syncVerified)
            .put("input_deleted", inputDeleted).put("offline", false)
            .put("app_startup_skipped", !startupRequested).put("snapshot_verified", digestVerified)
            .put("preserved", preserved).put("rule_count", current?.rules?.size ?: -1)
            .put("enabled_count", current?.rules?.count { it.enabled } ?: -1)
            .put("deleted_count", current?.rules?.count { it.deleted } ?: -1)
            .put("event_count", current?.events?.size ?: -1)
            .put("active_count", current?.ringing?.size ?: -1)
            .put("all_rules_off", current?.rules?.none { it.enabled } == true)
            .put("no_scheduled_test", current != null && current.scheduledTestId.isEmpty() && current.scheduledTestAt == 0L)
            .put("local_fcm_token_present", localTokenPresent)
        if (pcOffline) metadata.put("pc_online", false)
        finish(if (ok) Activity.RESULT_OK else Activity.RESULT_CANCELED, Bundle().apply {
            putString("metadata", metadata.toString())
        })
    }

    private fun consumePairingInput(input: File): ConnectionSettings {
        val bytes = ByteArray(MAX_INPUT_BYTES)
        try {
            check(input.canonicalFile == File(input.parentFile!!.canonicalFile, INPUT_NAME) && input.isFile && input.length() in 1..MAX_INPUT_BYTES.toLong())
            var count = 0
            FileInputStream(input).use { stream ->
                while (count < bytes.size) {
                    val next = stream.read(bytes, count, bytes.size - count)
                    if (next < 0) break
                    check(next > 0)
                    count += next
                }
            }
            check(count > 0 && input.length() == count.toLong())
            val json = JSONObject(String(bytes, 0, count, Charsets.UTF_8))
            val names = listOf("serverUrl", "deviceId", "deviceToken", "sitesAccessToken")
            check(json.length() == names.size && names.all { json.opt(it) is String })
            val settings = Validation.connection(ConnectionSettings(json.getString("serverUrl"), json.getString("deviceId"),
                json.getString("deviceToken"), json.getString("sitesAccessToken")), allowDebugLoopback = false)
            check(settings.configured && Validation.isSitesServerUrl(settings.serverUrl))
            return settings
        } finally {
            bytes.fill(0)
            check(!input.exists() || (input.isFile && input.delete()))
        }
    }

    private companion object {
        const val INPUT_NAME = "stocksleep-pairing.json"
        const val MAX_INPUT_BYTES = 16 * 1024
        const val SYNC_TIMEOUT_MS = 45_000L
    }
}
