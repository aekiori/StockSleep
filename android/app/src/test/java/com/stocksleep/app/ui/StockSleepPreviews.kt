package com.stocksleep.app.ui

import androidx.compose.runtime.Composable
import androidx.compose.ui.tooling.preview.Preview
import com.stocksleep.app.core.AlarmRule
import com.stocksleep.app.network.connectionHealthStatus

// Test source set only. These fixtures never create an Application, open storage, pair, sync, or play audio.
private const val now = 1_800_000_000_000L
private val rows = listOf(
    AlarmRule("fixture-target", "AAPL", "185.50", "lte", enabled = true, activationId = "sample-1",
        syncState = "synced", instrumentValidated = true, monitoring = true, lastSyncAt = now - 25_000),
    AlarmRule("fixture-rise", "NVDA", null, "rise", enabled = true, activationId = "sample-2",
        syncState = "synced", instrumentValidated = true, monitoring = true, lastSyncAt = now - 20_000,
        windowMinutes = 5, changePercent = "3"),
    AlarmRule("fixture-fall", "TSLA", null, "fall", enabled = false, activationId = "sample-3",
        syncState = "synced", instrumentValidated = true, windowMinutes = 15, changePercent = "2.5")
)
private val ok = connectionHealthStatus(true, true, true, true, true)

@Composable private fun FixtureHome(rules: List<AlarmRule>, dark: Boolean, status: String = ok,
                                    permissions: Int = 0, paired: Boolean = true) {
    StockSleepTheme(dark) {
        HomeScreen(homeState(rules, paired, status, now - 10_000, now, permissions),
            onAdd = {}, onEdit = {}, onToggle = { _, _ -> }, onSettings = {}, onRetry = {})
    }
}

@Composable private fun FixtureEditor(draft: AlarmDraft, dark: Boolean, index: Int? = null, errors: Boolean = false) {
    StockSleepTheme(dark) {
        val existing = index?.let { homeState(rows, true, ok, now, now).items[it] }
        EditorScreen(EditorState(draft, "기본 알람음", existing, submitted = errors),
            onDraft = {}, onSearch = {}, onSelect = {}, onSound = {}, onClose = {}, onSave = {}, onDelete = {})
    }
}

@Preview(widthDp = 412, heightDp = 892)
@Composable fun HomePreview() = FixtureHome(rows, false)

@Preview(widthDp = 412, heightDp = 892)
@Composable fun HomeDarkPreview() = FixtureHome(rows, true)

@Preview(widthDp = 412, heightDp = 892)
@Composable fun HomeEmptyPreview() = FixtureHome(emptyList(), false, paired = false)

@Preview(widthDp = 412, heightDp = 892)
@Composable fun HomeEmptyDarkPreview() = FixtureHome(emptyList(), true, paired = false)

@Preview(widthDp = 412, heightDp = 892)
@Composable fun HomeSinglePreview() = FixtureHome(rows.takeLast(1), false,
    connectionHealthStatus(true, true, true, false, false))

@Preview(widthDp = 320, heightDp = 620, fontScale = 1.4f)
@Composable fun HomeNarrowPreview() = FixtureHome(
    listOf(rows.first().copy(targetPrice = "999999999999.999999999999")) + rows.drop(1), false,
    connectionHealthStatus(true, true, true, false, false), permissions = 2)

@Preview(widthDp = 412, heightDp = 892)
@Composable fun AddPreview() = FixtureEditor(AlarmDraft(), false)

@Preview(widthDp = 412, heightDp = 892)
@Composable fun EditorPreview() = FixtureEditor(AlarmDraft.edit(rows[1]), false, 1)

@Preview(widthDp = 412, heightDp = 892)
@Composable fun EditorDarkPreview() = FixtureEditor(AlarmDraft.edit(rows[2]), true, 2)

@Preview(widthDp = 320, heightDp = 620, fontScale = 1.4f)
@Composable fun EditorErrorPreview() = FixtureEditor(AlarmDraft(mode = "fall", minutes = "391", percent = "100"),
    false, errors = true)
