package com.stocksleep.app.repair

import com.stocksleep.app.core.AlarmRule
import com.stocksleep.app.core.AlarmState
import com.stocksleep.app.core.ConnectionSettings
import java.io.File
import java.security.MessageDigest

/** Only used by the separate debug instrumentation APK and its isolated JVM tests. */
internal object RepairChecks {
    const val MODE = "verify_restored_online"

    /** The callback reads the production repository, including a fresh Keystore readback. */
    fun beforeApplication(
        mode: String?, directory: File, expectedDigest: String,
        load: () -> AlarmState
    ): AlarmState {
        check(mode == MODE)
        check(matches(snapshotFile(directory, required = true), expectedDigest))
        val state = load()
        check(silent(state))
        check(matches(snapshotFile(directory, required = true), expectedDigest))
        return state
    }

    fun silent(state: AlarmState): Boolean =
        state.rules.none { it.enabled } && state.ringing.isEmpty() &&
            state.scheduledTestId.isEmpty() && state.scheduledTestAt == 0L

    fun canPairFresh(state: AlarmState, stored: ConnectionSettings, expected: ConnectionSettings): Boolean =
        state == AlarmState() && expected.configured && (stored == expected ||
            (stored.serverUrl.isEmpty() && stored.deviceToken.isEmpty() && stored.sitesAccessToken.isEmpty()))

    fun snapshotFile(directory: File, required: Boolean): File {
        check(directory.isDirectory)
        val root = directory.canonicalFile
        for (name in listOf("alarm-state.json.bak", "alarm-state.json.new",
            "alarm-volume-lease.json", "alarm-volume-lease.json.bak", "alarm-volume-lease.json.new")) {
            check(!File(root, name).exists())
        }
        return File(root, "alarm-state.json").also {
            check(it.canonicalFile == it)
            if (required) check(it.isFile && it.length() > 0) else check(!it.exists())
        }
    }

    fun matches(file: File, expected: String): Boolean {
        if (!expected.matches(Regex("[a-f0-9]{64}"))) return false
        val hash = MessageDigest.getInstance("SHA-256")
        file.inputStream().buffered().use { input ->
            val bytes = ByteArray(8192)
            while (true) {
                val count = input.read(bytes)
                if (count < 0) break
                hash.update(bytes, 0, count)
            }
        }
        return hash.digest().joinToString("") { (it.toInt() and 255).toString(16).padStart(2, '0') } == expected
    }

    private fun AlarmRule.withoutReceipt() = copy(syncState = "pending", lastError = "",
        instrumentValidated = false, monitoring = false, lastSyncAt = 0, serverTriggered = false, registeredAt = 0)

    /** Receipts may advance and existing ACKs may drain. Rule identity, history and sound stay intact. */
    fun preservedAfterSync(before: AlarmState, after: AlarmState): Boolean {
        if (after.rules.any { it.syncState != "synced" || it.monitoring || it.lastError.isNotEmpty() }) return false
        return sameContent(before, after)
    }

    fun sameContent(before: AlarmState, after: AlarmState): Boolean {
        if (!silent(before) || !silent(after)) return false
        if (after.pendingAcks.any { it !in before.pendingAcks }) return false
        return before.copy(rules = before.rules.map { it.withoutReceipt() }, pendingAcks = emptyList()) ==
            after.copy(rules = after.rules.map { it.withoutReceipt() }, pendingAcks = emptyList())
    }
}
