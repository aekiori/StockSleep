package com.stocksleep.app.ui

import com.stocksleep.app.core.AlarmRule
import com.stocksleep.app.network.apiErrorMessage
import com.stocksleep.app.network.connectionHealthStatus
import org.junit.Assert.*
import org.junit.Test

class MonitoringStatusTest {
    private val now = 1_800_000_000_000L
    private val rule = AlarmRule("rule", "ABCD", "50", "lte", enabled = true, activationId = "first",
        syncState = "synced", instrumentValidated = true, monitoring = true, lastSyncAt = now)
    private val healthy = connectionHealthStatus(true, true, true, true, true)

    @Test fun bothTimestampsMustBeFreshIncludingTheExactBoundary() {
        for (stamp in listOf(now, now - 120_000, now - 120_001, now + 1, 0L)) {
            for (at in listOf(now, now - 120_000, now - 120_001, now + 1, 0L)) {
                val ui = homeState(listOf(rule.copy(lastSyncAt = stamp)), true, healthy, at, now)
                val live = stamp in (now - 120_000)..now && at in (now - 120_000)..now
                assertEquals("rule=$stamp server=$at", if (live) 1 else 0, ui.activeCount)
                assertEquals(if (live) RuleStatus.Monitoring else RuleStatus.Stale, ui.items.single().status)
                assertEquals(!live, ui.retry)
            }
        }
    }

    @Test fun reconnectOrOldHealthCannotKeepPriorMonitoringGreen() {
        val status = listOf(
            connectionHealthStatus(true, true, true, false, true) to LinkState.Waiting,
            connectionHealthStatus(true, true, true, true, false) to LinkState.NoPc,
            connectionHealthStatus(false, true, true, true, null) to LinkState.SyncError,
            connectionHealthStatus(true, false, true, true, null) to LinkState.NoDevice,
            connectionHealthStatus(true, true, false, true, null) to LinkState.NoDevice,
            "서버 확인 중" to LinkState.Checking, "알 수 없는 응답" to LinkState.Offline,
            "연결 또는 동기화 확인 필요" to LinkState.Offline,
            apiErrorMessage(401) to LinkState.Offline, apiErrorMessage(409) to LinkState.Offline,
            apiErrorMessage(503) to LinkState.Offline, apiErrorMessage(504) to LinkState.Offline
        )
        status.forEach { (message, expected) ->
            val ui = homeState(listOf(rule), true, message, now, now)
            assertEquals(expected, ui.link)
            assertEquals(0, ui.activeCount)
        }
        val noPair = homeState(listOf(rule), false, healthy, now, now)
        assertEquals(LinkState.Unpaired, noPair.link)
        assertEquals(RuleStatus.Disconnected, noPair.items.single().status)
        assertEquals(0, noPair.activeCount)
    }

    @Test fun onlyFreshEnabledConfirmedNonTriggeredRowsCount() {
        val rows = listOf(
            rule, rule.copy(deleted = true), rule.copy(enabled = false),
            rule.copy(enabled = false, syncState = "pending"), rule.copy(enabled = false, syncState = "error"),
            rule.copy(syncState = "pending"), rule.copy(syncState = "error"), rule.copy(serverTriggered = true),
            rule.copy(monitoring = false), rule.copy(syncState = "unknown")
        ).mapIndexed { index, entry -> entry.copy(id = index.toString()) }
        val ui = homeState(rows, true, healthy, now, now)
        assertEquals(1, ui.activeCount)
        assertEquals(listOf(RuleStatus.Monitoring, RuleStatus.Off, RuleStatus.OffPending, RuleStatus.OffError,
            RuleStatus.Pending, RuleStatus.Error, RuleStatus.Reached, RuleStatus.Waiting, RuleStatus.Error),
            ui.items.map { it.status })
        assertTrue(ui.retry)
    }

    @Test fun rulesRemainLocallyOffOrPendingEvenIfPcIsDown() {
        val down = connectionHealthStatus(true, true, true, true, false)
        val ui = homeState(listOf(rule.copy(enabled = false), rule.copy(syncState = "pending"), rule), true, down, now, now)
        assertEquals(listOf(RuleStatus.Off, RuleStatus.Pending, RuleStatus.Disconnected), ui.items.map { it.status })
        assertTrue(ui.retry)
        assertEquals(0, ui.activeCount)
    }

    @Test fun feedUnavailableWithoutEnabledRulesNeverImpliesMonitoring() {
        val idle = connectionHealthStatus(true, true, true, false, null)
        val ui = homeState(listOf(rule.copy(enabled = false)), true, idle, now, now)
        assertFalse(ui.anyEnabled)
        assertEquals(LinkState.Waiting, ui.link)
        assertEquals(0, ui.activeCount)
        assertTrue(homeState(emptyList(), true, idle, now, now).items.isEmpty())
    }
}
