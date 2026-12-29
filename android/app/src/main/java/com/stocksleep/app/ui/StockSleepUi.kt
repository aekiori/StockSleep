package com.stocksleep.app.ui

import android.media.RingtoneManager
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.Surface
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.core.net.toUri
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.alarm.AlarmController
import com.stocksleep.app.core.AlarmRule
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

internal fun time(value: Long): String = if (value == 0L) "아직 확인 없음"
    else DateTimeFormatter.ofPattern("yy.MM.dd HH:mm:ss").format(Instant.ofEpochMilli(value).atZone(ZoneId.systemDefault()))

@Composable
private fun soundTitle(uri: String, resumed: Int): String {
    val context = LocalContext.current
    return remember(uri, resumed) {
        if (uri.isBlank()) "기본 알람음" else runCatching {
            RingtoneManager.getRingtone(context, uri.toUri())?.getTitle(context)
        }.getOrNull()?.takeIf { it.isNotBlank() } ?: "선택한 시스템 알람음"
    }
}

@Composable
fun StockSleepRoot(app: StockSleepApp, resumed: Int, pickedSound: String?, onSoundConsumed: () -> Unit,
                   onPickSound: (String) -> Unit) {
    val context = LocalContext.current
    val focus = LocalFocusManager.current
    val repo = app.repository
    val snapshot by repo.snapshot.collectAsStateWithLifecycle()
    val settings by repo.connection.collectAsStateWithLifecycle()
    val status by app.sync.status.collectAsStateWithLifecycle()
    val checkedAt by app.sync.checkedAt.collectAsStateWithLifecycle()
    val ringing = snapshot.ringing.isNotEmpty()
    var page by rememberSaveable { mutableStateOf(Page.Home) }
    var draft by rememberSaveable { mutableStateOf(AlarmDraft()) }
    var testSound by rememberSaveable { mutableStateOf("") }
    var notice by remember { mutableStateOf("") }
    var error by remember { mutableStateOf("") }
    var submitted by rememberSaveable { mutableStateOf(false) }
    var search by remember { mutableStateOf(SearchState()) }
    val scope = rememberCoroutineScope()
    val homeScroll = rememberLazyListState()
    val editorScroll = rememberScrollState()
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    var clock by remember { mutableLongStateOf(System.currentTimeMillis()) }
    LaunchedEffect(lifecycle, resumed, checkedAt, snapshot.rules) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            val stamps = snapshot.rules.map { it.lastSyncAt } + checkedAt
            while (true) {
                val now = System.currentTimeMillis()
                clock = now
                val untilExpiry = stamps.filter { it in 1..now && now - it <= 120_000L }
                    .minOfOrNull { 120_001L - (now - it) } ?: 15_000L
                delay(untilExpiry.coerceAtMost(15_000L))
            }
        }
    }
    val missing = remember(resumed, page) { AlarmController.readiness(context) }
    val home = homeState(snapshot.rules, settings.configured, status, checkedAt, clock, missing.size,
        if (!repo.usable) snapshot.diagnostic else "", events = snapshot.events)
    val selected = home.items.firstOrNull { it.rule.id == draft.id }

    fun navigate(next: Page) {
        focus.clearFocus()
        search = SearchState()
        error = ""
        notice = ""
        if (next == Page.Home) {
            draft = AlarmDraft()
            submitted = false
        }
        page = next
    }
    fun back() {
        if (page == Page.Settings) repo.secureSettings.setPrepared()
        navigate(page.parent())
    }
    fun edit(rule: AlarmRule?) {
        draft = if (rule == null) AlarmDraft() else AlarmDraft.edit(rule)
        submitted = false
        scope.launch { editorScroll.scrollTo(0) }
        navigate(Page.Editor)
    }
    fun preparePreview() {
        submitted = true
        if (!draft.errors(true).valid) { error = "종목과 조건을 먼저 입력해 주세요."; return }
        runCatching { draft.plan(System.currentTimeMillis()) }
            .onSuccess { navigate(Page.Simulation) }
            .onFailure { error = it.message ?: "입력 조건을 확인해 주세요." }
    }
    fun save() {
        if (page != Page.Editor || repo.snapshot.value.ringing.isNotEmpty()) return
        submitted = true
        error = ""
        if (!draft.errors(submitted = true).valid) return
        runCatching {
            repo.savePlan(draft.plan(System.currentTimeMillis()))
        }.onSuccess { saved ->
            val staged = draft.advanced.staged
            navigate(Page.Home)
            notice = when {
                staged -> "1단계 일반 알림과 2단계 기상 알람을 따로 저장했어요."
                !saved.enabled -> "꺼진 상태로 수정했어요."
                saved.conditions.isNotEmpty() -> "조건 ${saved.conditions.size}개를 한 알람으로 저장했어요. 서버 확인 후 감시를 시작해요."
                else -> "저장했어요. 서버 확인 후 감시를 시작해요."
            }
            val row = repo.rules.value.indexOfFirst { it.id == saved.id }
            if (row > 1) scope.launch { homeScroll.scrollToItem(row + 1) }
            else scope.launch { homeScroll.scrollToItem(0) }
        }.onFailure { error = if (it is IllegalArgumentException) it.message ?: "입력값을 확인해 주세요." else "알람을 저장하지 못했어요." }
    }
    fun requestSearch() {
        val request = SearchRequest(draft.symbol)
        search = SearchState(pending = request)
        scope.launch {
            val results = try { app.sync.searchInstruments(request.query) }
                catch (e: CancellationException) { throw e }
                catch (_: Exception) { null }
            search = search.complete(request, draft.symbol, results)
        }
    }

    LaunchedEffect(notice) { if (notice.isNotBlank()) { delay(4_500); notice = "" } }
    LaunchedEffect(pickedSound) {
        if (pickedSound != null) {
            if (!ringing && page == Page.Sound) draft = draft.copy(sound = pickedSound)
            if (!ringing && page == Page.TestSound) testSound = pickedSound
            onSoundConsumed()
        }
    }
    LaunchedEffect(ringing) { if (ringing) navigate(Page.Home) }
    BackHandler(enabled = !ringing && page != Page.Home) { back() }
    StockSleepTheme {
        Surface(Modifier.fillMaxSize().semantics { testTagsAsResourceId = true }, color = palette.background) {
            if (ringing) RingingContent(app) { navigate(Page.Home) }
            else when (page) {
                Page.Home -> HomeScreen(home, onAdd = { edit(null) }, onEdit = { edit(it) },
                    onToggle = { rule, enabled ->
                        if (enabled && (rule.options?.endAt ?: Long.MAX_VALUE) <= System.currentTimeMillis())
                            notice = "시간이 지난 알람이에요. 카드를 눌러 시간을 바꿔 주세요."
                        else if (repo.snapshot.value.ringing.isEmpty())
                            runCatching { repo.setEnabled(rule.id, enabled) }
                                .onFailure { notice = "알람 변경을 저장하지 못했어요." }
                    }, onSettings = { navigate(Page.Settings) }, onRetry = { app.sync.syncNow() },
                    listState = homeScroll, notice = notice, onNight = { navigate(Page.Night) },
                    onMorning = { navigate(Page.Morning) })
                Page.Night -> NightScreen(app, resumed, missing, onMorning = { navigate(Page.Morning) },
                    onSettings = { navigate(Page.Settings) }, back = { back() })
                Page.Morning -> MorningScreen(app) { back() }
                Page.Simulation -> SimulationScreen(app, draft) { back() }
                Page.Editor -> EditorScreen(
                    EditorState(draft, soundTitle(draft.sound, resumed), selected, search, submitted, error, repo.usable),
                    onDraft = {
                        if (it.symbol != draft.symbol) search = SearchState()
                        draft = it
                        error = ""
                    }, onSearch = { requestSearch() }, onSelect = { item ->
                        draft = draft.picked(item)
                        search = SearchState()
                        error = ""
                    }, onSound = { navigate(Page.Sound) }, onClose = { back() }, onSave = { save() },
                    onDelete = {
                        if (selected != null && repo.snapshot.value.ringing.isEmpty()) runCatching { repo.deleteRule(selected.rule.id) }
                            .onSuccess { navigate(Page.Home); notice = "알람을 삭제했어요." }
                            .onFailure { error = "삭제를 저장하지 못했어요." }
                    }, scroll = editorScroll, onSimulation = { preparePreview() })
                Page.Sound, Page.TestSound -> {
                    val sound = if (page == Page.Sound) draft.sound else testSound
                    SoundSettings(app, sound, soundTitle(sound, resumed), onPickSound) { back() }
                }
                Page.Settings -> SettingsHome(home.link, missing, snapshot, { navigate(it) }) { back() }
                Page.Server -> ServerSettings(app, status, checkedAt, home.link) { back() }
                Page.Permissions -> PermissionSettings(app, resumed) { back() }
                Page.DeviceTest -> DeviceTestSettings(app, testSound, soundTitle(testSound, resumed),
                    onSound = { navigate(Page.TestSound) }) { back() }
            }
        }
    }
}
