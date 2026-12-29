package com.stocksleep.app.ui

import android.media.AudioManager
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.*
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.alarm.AlarmController
import com.stocksleep.app.core.alertTitle
import com.stocksleep.app.core.alertDetails
import com.stocksleep.app.core.condition
import com.stocksleep.app.network.canInspect
import kotlinx.coroutines.delay

@Composable
internal fun SoundSettings(app: StockSleepApp, uri: String, title: String, pick: (String) -> Unit, back: () -> Unit) {
    val context = LocalContext.current
    var error by remember(uri) { mutableStateOf("") }
    DisposableEffect(uri) { onDispose { AlarmController.stopPreview() } }
    PageLayout {
        PageBar("알람 소리", back)
        Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(top = 16.dp)) {
            DetailRow(Mark.Speaker, title, "시스템에서 소리 선택", "sound_picker") {
                AlarmController.stopPreview()
                runCatching { pick(uri) }.onFailure { error = "소리 선택 화면을 열지 못했어요." }
            }
            AlarmVolumePolicy(app)
            Text("미리 듣기", style = fonts.titleMedium, modifier = Modifier.padding(top = 28.dp, bottom = 8.dp))
            Text("최대 알람 음량으로 최대 8초간 재생해요. 기기를 귀에서 멀리 두세요.", style = fonts.bodyLarge)
            Note("시스템 소리 선택 화면의 미리 듣기 음량은 다를 수 있어요.", Modifier.padding(top = 6.dp))
            Spacer(Modifier.height(16.dp))
            PrimaryAction("최대 음량으로 듣기", "sound_preview", mark = Mark.Play) {
                error = ""
                runCatching { AlarmController.previewSound(context, uri) }.onFailure { error = "재생할 수 없어요. 알람 음량과 소리를 확인해 주세요." }
            }
            if (error.isNotBlank()) Note(error, Modifier.padding(top = 12.dp), error = true)
            Spacer(Modifier.height(16.dp))
        }
        OutlinedButton(onClick = { AlarmController.stopPreview() }, shape = fieldShape, modifier = Modifier.fillMaxWidth()
            .padding(vertical = 14.dp).heightIn(min = 58.dp).testTag("preview_stop")) {
            Glyph(Mark.Stop, 21.dp, LocalContentColor.current)
            Spacer(Modifier.width(10.dp))
            Text("미리 듣기 중지")
        }
    }
}

@Composable
fun RingingContent(app: StockSleepApp, onStopped: () -> Unit) {
    val context = LocalContext.current
    val state by app.repository.snapshot.collectAsStateWithLifecycle()
    val events = state.ringing
    PageLayout {
        Column(Modifier.fillMaxSize().semantics { testTagsAsResourceId = true }) {
            // Never put the local stop button inside a scrolling list of events.
            Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(top = 26.dp)) {
                Brand()
                Row(Modifier.fillMaxWidth().padding(vertical = 25.dp), verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(13.dp)) {
                    Box(Modifier.size(48.dp).background(palette.primaryContainer, CircleShape), contentAlignment = Alignment.Center) {
                        Glyph(Mark.Bell, 26.dp, palette.primary)
                    }
                    Column {
                        Text(if (events.size > 1) "알람 ${events.size}개" else "알람", style = fonts.headlineSmall)
                        Note("직접 끌 때까지 반복해요.")
                    }
                }
                events.forEach { event ->
                    key(event.eventId) {
                    Surface(Modifier.fillMaxWidth(), shape = cardShape) {
                        Column(Modifier.padding(20.dp)) {
                            Text(event.alertTitle(), style = fonts.headlineSmall, modifier = Modifier.semantics { heading() })
                            if (event.isWatchdog) {
                                Note(event.alertDetails(), Modifier.padding(top = 12.dp))
                                Note("확인 기한 경과 · ${time(event.detectedAt)}")
                            } else if (event.isLocalTest) {
                                Note("이 기기에서 예약한 시험이에요. 원격 수신과 주가 감시는 따로 확인해야 해요.",
                                    Modifier.padding(top = 12.dp))
                            } else {
                                Text(event.condition.description(), style = fonts.titleMedium, modifier = Modifier.padding(top = 8.dp))
                                Note("감지 가격 · USD", Modifier.padding(top = 23.dp))
                                Text("$${event.triggerPrice}", color = palette.primary, style = fonts.headlineLarge,
                                    fontSize = if (event.triggerPrice.length > 12) 23.sp else 35.sp)
                                Note("체결 시각 ${time(event.marketEventTime)}")
                                if (event.condition.movement) {
                                    HorizontalDivider(Modifier.padding(vertical = 17.dp))
                                    Text("기준 ${if (event.options?.anchor == "open_gap") "전일 종가(수정 전)" else event.condition.referenceLabel} · $${event.referencePrice} (USD)", style = fonts.titleMedium)
                                    if (event.options?.anchor == "open_gap") {
                                        Note("전 거래일 정규장 종료 예정 시각 · ${time(event.referenceMarketEventTime!!)}")
                                        Text("시가 · $${event.evidence!!.openPrice} (USD)", style = fonts.titleMedium)
                                        Note("정규장 개장 예정 시각 · ${time(event.evidence.openAt!!)}")
                                        Note("당일 시가는 이후 정정될 수 있어요.")
                                    } else Note("기준 체결 ${time(requireNotNull(event.referenceMarketEventTime))}")
                                }
                                Note("감지 시각 ${time(event.detectedAt)}", Modifier.padding(top = 7.dp))
                                val proof = event.evidence
                                proof?.holdStartedAt?.let { Note("유지 시작 · ${time(it)}") }
                                proof?.volumeNow?.let { Note("최근 5분 ${it}주 · 직전 5분 ${proof.volumeBefore}주") }
                                proof?.peerPrice?.let { Note("${event.options?.peerSymbol} 기준 USD ${proof.peerReferencePrice} → USD $it") }
                            }
                            val row = state.events.firstOrNull { it.event.eventId == event.eventId }
                            if (row?.lastFailure?.isNotBlank() == true) Note(row.lastFailure, Modifier.padding(top = 12.dp), error = true)
                        }
                    }
                    if (state.canInspect(event)) RingContext(app, event)
                    Spacer(Modifier.height(14.dp))
                    }
                }
                if (state.events.any { !it.dismissed && it.lastFailure.isNotBlank() }) {
                    TextButton(onClick = { AlarmController.start(context) },
                        modifier = Modifier.fillMaxWidth().testTag("alarm_retry_visible")) { Text("이 화면에서 다시 재생") }
                }
                AlarmVolumePolicy(app)
                Note("네트워크 없이도 바로 끌 수 있어요.", Modifier.padding(vertical = 14.dp))
            }
            Box(Modifier.padding(top = 12.dp, bottom = 18.dp)) {
                PrimaryAction(if (events.size > 1) "알람 모두 끄기" else "알람 끄기",
                    "alarm_stop", mark = Mark.Stop, large = true) {
                    try { AlarmController.stopAll(context) } finally { onStopped() }
                }
            }
        }
    }
}

/** Fixed product policy. Read actual system state without offering a competing volume control. */
@Composable internal fun AlarmVolumePolicy(app: StockSleepApp) {
    val context = LocalContext.current
    val audio = remember { context.getSystemService(AudioManager::class.java) }
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    val maximum = remember { audio.getStreamMaxVolume(AudioManager.STREAM_ALARM) }
    val status by app.maximumAlarmVolume.status.collectAsStateWithLifecycle()
    var level by remember { mutableIntStateOf(audio.getStreamVolume(AudioManager.STREAM_ALARM)) }
    var muted by remember { mutableStateOf(audio.isStreamMute(AudioManager.STREAM_ALARM)) }
    LaunchedEffect(audio, lifecycle) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            while (true) {
                level = audio.getStreamVolume(AudioManager.STREAM_ALARM)
                muted = audio.isStreamMute(AudioManager.STREAM_ALARM)
                delay(500)
            }
        }
    }
    Column(Modifier.fillMaxWidth().padding(top = 14.dp).background(palette.surface, fieldShape).padding(17.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text("알람은 최대 음량으로 울려요 · $maximum / $maximum", style = fonts.bodyMedium, fontWeight = FontWeight.SemiBold, modifier = Modifier.testTag("alarm_volume_policy"))
        Text("현재 시스템 알람 음량 · $level / $maximum${if (muted) " · 음소거" else ""}", style = MaterialTheme.typography.bodySmall, modifier = Modifier.testTag("alarm_volume_level"))
        Text("재생을 끄면 이전 알람 음량으로 돌아가요. 진동·무음 모드는 바꾸지 않아요.", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
        if (status.active && (level != maximum || muted)) Text("최대 음량 요청의 적용 상태를 확인하고 있어요.", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.error, modifier = Modifier.testTag("alarm_volume_warning"))
        if (status.issue.isNotBlank()) Text(status.issue, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.error, modifier = Modifier.testTag("alarm_volume_issue"))
    }
}
