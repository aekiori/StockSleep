package com.stocksleep.app.ui

import android.content.Context
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.*
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.core.Validation
import com.stocksleep.app.network.*
import kotlinx.coroutines.*

@Composable internal fun Panel(title: String, content: @Composable ColumnScope.() -> Unit) {
    Surface(Modifier.fillMaxWidth(), shape = cardShape) {
        Column(Modifier.padding(19.dp), verticalArrangement = Arrangement.spacedBy(9.dp)) {
            Text(title, style = fonts.titleMedium, modifier = Modifier.semantics { heading() })
            content()
        }
    }
}

@Composable internal fun Reading(label: String, value: String, warning: Boolean = false) {
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically) {
        Text(label, style = fonts.bodyMedium, color = palette.onSurfaceVariant, modifier = Modifier.weight(0.41f))
        Text(value, style = fonts.bodyMedium, color = if (warning) palette.error else palette.onSurface,
            modifier = Modifier.weight(0.59f), textAlign = androidx.compose.ui.text.style.TextAlign.End)
    }
}

@Composable internal fun WaitLine(message: String) {
    Row(Modifier.fillMaxWidth().padding(vertical = 9.dp), verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(13.dp)) {
        CircularProgressIndicator(Modifier.size(19.dp), strokeWidth = 2.dp)
        Text(message, style = fonts.bodyMedium, modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite })
    }
}

private fun bluetooth(context: Context) = runCatching {
    context.getSystemService(AudioManager::class.java).getDevices(AudioManager.GET_DEVICES_OUTPUTS).any {
        it.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP || it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
            it.type == AudioDeviceInfo.TYPE_HEARING_AID ||
            (Build.VERSION.SDK_INT >= 31 && (it.type == AudioDeviceInfo.TYPE_BLE_HEADSET || it.type == AudioDeviceInfo.TYPE_BLE_SPEAKER)) ||
            (Build.VERSION.SDK_INT >= 33 && it.type == AudioDeviceInfo.TYPE_BLE_BROADCAST)
    }
}.getOrNull()

internal fun stateLabel(state: String?) = when (state) {
    "fresh" -> "최근 체결 확인"
    "subscription_pending" -> "구독 대기"
    "no_recent_eligible_trade" -> "최근 유효 체결 없음"
    "transport_disconnected" -> "시세 연결 끊김"
    "market_closed" -> "장 마감"
    "calendar_unknown" -> "거래일 미확인"
    "unsupported_instrument" -> "미지원 종목"
    else -> "상태 미확인"
}

private fun flag(value: Boolean?, yes: String, no: String) = when (value) {
    true -> yes
    false -> no
    null -> "미확인"
}

@Composable internal fun NightScreen(app: StockSleepApp, resumed: Int, missing: List<String>,
                                      onMorning: () -> Unit, onSettings: () -> Unit, back: () -> Unit) {
    val client = app.night
    val connection by app.repository.connection.collectAsStateWithLifecycle()
    val state by app.repository.snapshot.collectAsStateWithLifecycle()
    val context = LocalContext.current
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    val scope = rememberCoroutineScope()
    var health by remember(connection) { mutableStateOf<NightHealth?>(null) }
    var session by remember(connection) { mutableStateOf<Session?>(null) }
    var commandFailure by remember(connection) { mutableStateOf("") }
    var failure by remember(connection) { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    var refreshing by remember { mutableStateOf(false) }
    var optedIn by remember(connection) { mutableStateOf(client.optedIn) }
    var hasBluetooth by remember { mutableStateOf(bluetooth(context)) }
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    var refresh by remember { mutableIntStateOf(0) }
    val sites = Validation.isSitesServerUrl(connection.serverUrl)
    val symbols = activeSymbols(state.rules, now, true)
    LaunchedEffect(lifecycle, resumed, refresh, connection, busy) {
        if (busy) return@LaunchedEffect
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
            while (isActive) {
                client.refreshWatch()
                now = System.currentTimeMillis()
                hasBluetooth = bluetooth(context)
                refreshing = true
                try {
                    health = client.health()
                    now = System.currentTimeMillis()
                    if (health?.pcOnline == false) {
                        failure = "PC가 중계에 연결되지 않았어요. PC에서 StockSleep을 실행해 주세요."
                        session = null
                    } else {
                        session = client.session()
                        failure = ""
                    }
                } catch (e: CancellationException) { throw e }
                catch (e: Exception) { failure = nightError(e); session = null; health = null }
                finally { refreshing = false }
                repeat(6) { delay(5000); now = System.currentTimeMillis() }
            }
        }
    }
    fun changeSession(stopId: String?) {
        if (busy) return
        busy = true
        commandFailure = ""
        failure = ""
        scope.launch {
            try {
                session = if (stopId == null) client.session("start") else client.session("stop", stopId)
                now = System.currentTimeMillis()
            } catch (e: CancellationException) { throw e }
            catch (e: Exception) { commandFailure = nightError(e) }
            finally { busy = false }
        }
    }
    fun changeWatch(minutes: Int?) {
        if (busy) return
        busy = true
        commandFailure = ""
        scope.launch {
            try { client.setWatch(minutes) }
            catch (e: CancellationException) { throw e }
            catch (e: Exception) { commandFailure = nightError(e) }
            finally {
                now = System.currentTimeMillis()
                busy = false
            }
        }
    }
    NightContent(
        current = session, latest = health, now = now, symbols = symbols, configured = connection.configured,
        sites = sites, missing = missing, hasBluetooth = hasBluetooth, lastSoundConfirmedAt = state.lastSoundConfirmedAt,
        optedIn = optedIn, pending = client.pendingStart, savedActive = client.lastId?.takeIf { client.end > now },
        lastCheck = client.lastCheck, lastObservation = client.lastObservation, failure = failure,
        commandFailure = commandFailure, busy = busy, refreshing = refreshing, onMorning = onMorning,
        onSettings = onSettings, back = back, onSession = ::changeSession, retry = { refresh++ },
        onAlerts = { optedIn = it; client.alerts(it) }, watch = client.watch, onWatch = ::changeWatch
    )
}

@Composable internal fun NightContent(
    current: Session?, latest: NightHealth?, now: Long, symbols: Set<String>, configured: Boolean,
    sites: Boolean, missing: List<String>, hasBluetooth: Boolean?, lastSoundConfirmedAt: Long, optedIn: Boolean,
    pending: String? = null, savedActive: String? = null, lastCheck: Long = 0, lastObservation: String? = null,
    failure: String = "", commandFailure: String = "", busy: Boolean = false, refreshing: Boolean = false,
    onMorning: () -> Unit, onSettings: () -> Unit, back: () -> Unit, onSession: (String?) -> Unit,
    retry: () -> Unit, onAlerts: (Boolean) -> Unit,
    watch: WatchView = WatchView(), onWatch: (Int?) -> Unit = {}
) {
    val running = current?.live(now) == true
    val stopId = if (running) current?.id else if (current == null) savedActive else null
    val online = latest?.pcOnline != false && (!sites || latest?.pcOnline == true)
    val checked = latest?.checked
    val fresh = online && checked != null && now - checked in -15_000..60_000
    val feed = latest.takeIf { fresh }
    PageLayout {
        PageBar("취침 점검", back, "night_back") {
            RoundAction(Mark.Refresh, "상태 다시 확인", "night_refresh") { retry() }
        }
        Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(top = 10.dp, bottom = 24.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp)) {
            Surface(Modifier.fillMaxWidth(), color = palette.primaryContainer, shape = cardShape) {
                Column(Modifier.padding(21.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Glyph(Mark.Moon, 29.dp, palette.primary)
                    Text(when {
                        busy -> "PC 응답 대기 중"
                        running -> if (current?.test == true) "시험 기록 중" else "취침 기록 중"
                        !configured -> "서버 연결이 필요해요"
                        savedActive != null && current == null -> "기록 상태 확인 필요"
                        pending != null -> "시작 응답 확인 필요"
                        current == null -> if (refreshing) "상태 확인 중" else "PC 상태 미확인"
                        symbols.isEmpty() -> "먼저 알람을 켜 주세요"
                        else -> "오늘 밤 준비하기"
                    }, color = palette.onSurface, style = fonts.headlineSmall)
                    Note(if (running) "종료 예정 ${time(current?.end ?: 0)} · 기록을 끝내도 알람은 그대로예요."
                        else "켜 둔 알람으로 PC에 관측 기록을 남겨요. 정규장 종료 또는 최대 12시간까지예요.")
                    if (current?.test == true) Note("시험 서버 · 실제 시세 감시가 아니에요.", error = true)
                    if (current?.journalError == true) Note("PC 기록이 일부 누락될 수 있어요.", error = true)
                    if (commandFailure.isNotEmpty()) Note(commandFailure, error = true)
                    if (failure.isNotEmpty()) Note(failure, error = true)
                    if (refreshing || busy) WaitLine(if (busy) "기기 동기화와 PC 응답 확인 중" else "최신 상태 확인 중")
                    if (configured) {
                        PrimaryAction(if (stopId != null) "취침 기록 종료" else if (pending != null) "같은 요청으로 다시 시작" else "취침 기록 시작",
                            "night_toggle", !busy && !refreshing && (stopId != null || (symbols.isNotEmpty() && current != null)),
                            if (stopId != null) Mark.Stop else Mark.Moon) { onSession(stopId) }
                    } else PrimaryAction("연결 설정 열기", "night_pair", onClick = onSettings)
                }
            }
            WatchPanel(watch, running && current?.test == false, busy, now, onWatch)
            Panel("연결과 전달") {
                Reading("PC 연결", if (sites) flag(latest?.pcOnline, "중계 응답 확인", "연결 끊김")
                    else if (fresh) "직접 연결 확인" else "미확인", latest?.pcOnline == false)
                Reading("미국 정규장", when (feed?.session) { "regular_open" -> "개장 중"; "closed" -> "장 마감"; else -> "미확인" })
                Reading("시세 연결", flag(feed?.transport, "연결 확인", "준비 안 됨"))
                Reading("기기 등록", flag(feed?.registered, "등록됨", "등록 필요"))
                Reading("원격 발송", flag(feed?.delivery, "준비됨", "준비 안 됨"), feed?.delivery == false)
                Reading("PC 절전 방지", when {
                    current?.test == true -> "시험 환경"
                    current?.prevented == true && current.sleep == "active" -> "Windows 요청 적용"
                    current?.sleep == "unsupported" -> "지원 안 됨"
                    current?.sleep == "inactive" -> "미적용"
                    current?.sleep == "failed" -> "적용 실패"
                    else -> "미확인"
                })
                if (checked != null) Note("PC 마지막 확인 ${time(checked)}")
                Note("절전 방지는 전원 종료나 덮개 닫기를 막지 못해요. PC 창을 열어 두세요.")
            }
            Panel("종목별 상태") {
                if (symbols.isEmpty()) Note("감시할 알람이 없어요.")
                symbols.forEach { ticker ->
                    val row = feed?.symbols?.find { it.symbol == ticker }
                    Reading(ticker, stateLabel(row?.state))
                    if (row != null) {
                        Note(flag(row.subscribed, "구독 확인", "구독 대기") + (row.lastAt?.let { " · 마지막 체결 ${time(it)}" } ?: ""))
                        row.openGap?.let { open ->
                            Note(when (open) {
                                "daily_verified" -> "전일 종가 확인 · 수정 전"
                                "daily_pending" -> "전일 종가 조회 대기"
                                "daily_loading" -> "전일 종가 조회 중"
                                else -> "개장 기준 확인 불가"
                            })
                        }
                        row.gapAt?.let { Note("공백 시작 ${time(it)}", error = true) }
                    }
                }
                Note("구독과 실제 체결은 달라요. 최종 감시 여부는 내 알람의 개별 상태를 확인해 주세요.")
            }
            Panel("휴대폰") {
                if (missing.isEmpty()) Note("알림 권한 조건 확인됨") else missing.forEach { Note(it, error = true) }
                Reading("블루투스 출력", flag(hasBluetooth, "연결 기기 있음", "감지 안 됨"))
                Note("블루투스 연결 시 재생 경로가 달라질 수 있어요. 실제 청취는 따로 확인해 주세요.")
                Note("직접 확인한 마지막 시각 · ${time(lastSoundConfirmedAt)}")
                TextButton(onClick = onSettings) { Text("권한과 기기 시험 열기") }
            }
            Panel("취침 중 연결 장애") {
                ToggleLine("오래 끊기면 일반 알림", optedIn, "night_loss") { onAlerts(it) }
                Note("개인 중계에 연결된 취침 기록 중에만 확인해요. 폰이 두 번 이상 PC 또는 시세 단절을 확인하면 일반 알림을 보내요.")
                Note("Android에 약 15분 간격으로 요청해요. 절전이나 통신 상태에 따라 늦어지거나 확인하지 못할 수 있어요.")
                if (!sites) Note("일반 장애 알림은 개인 중계 연결에서만 쓸 수 있어요.")
                if (lastCheck > 0) Note("${time(lastCheck)} · ${lastObservation.orEmpty()}")
            }
            DetailRow(Mark.Rise, "아침 리포트", "최근 관측과 전달 내역", "night_morning", onMorning)
        }
    }
}

@Composable private fun WatchPanel(view: WatchView, running: Boolean, busy: Boolean, now: Long, onWatch: (Int?) -> Unit) {
    var minutes by remember { mutableIntStateOf(15) }
    val plan = view.plan
    Panel("감시 확인이 끊기면 깨우기") {
        Note("이번 취침 기록의 미국 정규장에만 적용돼요. 기상 알람별로 PC의 시세 구독과 발송 상태를 확인해요.")
        Note("폰만 오프라인이거나 절전으로 신호가 늦어도 울릴 수 있어요. 시스템 상태에 따라 경보도 늦어질 수 있어요.")
        view.error?.let { Note(it, error = true) }
        if (plan == null) {
            if (running) {
                Text("정상 확인을 기다릴 시간", style = fonts.bodyMedium)
                Row(Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(5.dp)) {
                    watchMinutes.forEach { n ->
                        FilterChip(selected = n == minutes, onClick = { minutes = n },
                            label = { Text("${n}분") }, enabled = !busy, modifier = Modifier.testTag("watch_minutes_$n"))
                    }
                }
                PrimaryAction("이번 취침에만 켜기", "watch_enable", !busy, Mark.Moon) { onWatch(minutes) }
            } else Note("꺼짐 · 실제 취침 기록을 시작한 뒤 선택할 수 있어요.")
        } else {
            val due = plan.dueAt
            val active = plan.targets.values.filter { now in it.from until it.until }
            val confirmed = active.count { it.confirmed > 0L && it.warned == 0L && now - it.confirmed < plan.minutes * 60_000L }
            Reading("대기 시간", "${plan.minutes}분")
            Reading("정상 신호", if (active.isEmpty()) "감시 시간 대기" else "${active.size}건 중 ${confirmed}건 확인",
                active.size > confirmed)
            if (active.any { it.confirmed == 0L }) Note("아직 첫 정상 신호를 받지 못한 기상 알람이 있어요.", error = true)
            active.map { it.confirmed }.filter { it > 0L }.minOrNull()?.let {
                Reading(if (active.size > 1) "가장 오래된 확인" else "마지막 확인", time(it))
            }
            if (view.error == null && due != null) Reading("다음 확인 기한", time(due), now >= due)
            if (active.any { it.warned > 0 }) Note("경보를 보냈어요. 새 정상 신호가 와야 같은 알람의 경보를 다시 예약해요.")
            if (due == null && active.none { it.warned > 0 }) Note("남은 감시 시간이 짧아 추가 예약이 없어요.")
            Reading("정규장 감시 종료", time(plan.end))
            OutlinedButton(onClick = { onWatch(null) }, enabled = !busy,
                modifier = Modifier.fillMaxWidth().testTag("watch_disable")) { Text("이번 취침 경보 끄기") }
        }
    }
}
