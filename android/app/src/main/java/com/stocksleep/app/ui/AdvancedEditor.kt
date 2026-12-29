package com.stocksleep.app.ui

import android.app.DatePickerDialog
import android.app.TimePickerDialog
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.*
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.stocksleep.app.core.ExchangeTime
import java.time.Instant
import java.time.ZoneId
import java.time.ZonedDateTime

@Composable internal fun ToggleLine(label: String, checked: Boolean, tag: String, change: (Boolean) -> Unit) {
    Row(Modifier.fillMaxWidth().padding(vertical = 3.dp), verticalAlignment = Alignment.CenterVertically) {
        Text(label, Modifier.weight(1f).padding(end = 12.dp), style = fonts.bodyLarge)
        Switch(checked, onCheckedChange = change, modifier = Modifier.testTag(tag).semantics { contentDescription = label })
    }
}

@Composable private fun Entry(title: String, text: String, tag: String,
                               type: KeyboardType = KeyboardType.Decimal, change: (String) -> Unit) {
    OutlinedTextField(text, change, label = { Text(title, style = fonts.bodyMedium) }, singleLine = true,
        shape = fieldShape, keyboardOptions = KeyboardOptions(keyboardType = type, autoCorrectEnabled = false),
        modifier = Modifier.fillMaxWidth().testTag(tag))
}

@Composable private fun ChooseTime(at: Long, label: String, tag: String, change: (Long) -> Unit) {
    val context = LocalContext.current
    val zone = ZoneId.systemDefault()
    val current = Instant.ofEpochMilli(at).atZone(zone)
    TextButton(onClick = {
        DatePickerDialog(context, { _, year, month, day ->
            TimePickerDialog(context, { _, hour, minute ->
                change(ZonedDateTime.of(year, month + 1, day, hour, minute, 0, 0, zone).toInstant().toEpochMilli())
            }, current.hour, current.minute, true).show()
        }, current.year, current.monthValue - 1, current.dayOfMonth).show()
    }, modifier = Modifier.fillMaxWidth().testTag(tag)) { Text("$label    ${shortTime(at)}") }
}

@Composable internal fun AdvancedEditor(
    draft: AlarmDraft, submitted: Boolean, update: (AlarmDraft) -> Unit,
    sound: String, onSound: () -> Unit, onSimulation: () -> Unit
) {
    val a = draft.advanced
    fun change(next: AdvancedDraft) = update(draft.copy(advanced = next))
    var expanded by rememberSaveable { mutableStateOf(a.extrasPresent()) }
    val invalid = runCatching { draft.plan(System.currentTimeMillis()) }.exceptionOrNull()
    Text("알림 방식", style = fonts.titleMedium)
    Spacer(Modifier.height(10.dp))
    ChoiceGroup(listOf("ring" to "기상 알람", "notify" to "일반 알림", "record" to "기록만"), a.action, "action") {
        change(a.copy(action = it, staged = it == "ring" && a.staged))
    }
    Note(when (a.action) {
        "record" -> "PC에만 기록해요. 폰으로 알림을 보내지 않아요."
        "notify" -> "휴대폰의 일반 알림 설정을 따라 한 번 알려요."
        else -> "한 번 감지하면 직접 끌 때까지 반복해요."
    }, Modifier.padding(vertical = 10.dp))
    if (a.action == "ring") {
        SoundRow(sound, onSound)
        if (draft.id == null && draft.movement && !draft.grouped) {
            ToggleLine("기상 알람 전에 한 번 더 알리기", a.staged, "stage_enable") { change(a.copy(staged = it)) }
            if (a.staged) {
                Entry("1단계 일반 알림 · %", a.firstPercent, "stage_percent") { change(a.copy(firstPercent = it)) }
                Note("2단계는 위에서 정한 ${draft.percent.ifBlank { "변동률" }}% 기상 알람이에요. 각 단계는 별도로 한 번씩 작동하며, 한 체결에 둘 다 만족할 수 있어요.",
                    Modifier.padding(top = 9.dp))
            }
        }
    }
    Spacer(Modifier.height(12.dp))
    if (draft.grouped) Note("유지 시간·거래량·비교 종목·시간 지정·두 단계 알림은 한 줄일 때만 쓸 수 있어요.")
    else DetailRow(Mark.Gear, "추가 조건", if (expanded) "접기" else buildList {
        if (!draft.movement && a.hold.isNotEmpty()) add("${a.hold}초 유지")
        if (a.volume.isNotEmpty()) add("거래량 ${a.volume}배")
        if (a.usePeer) add("비교 종목")
        if (a.limited) add("시간 지정")
    }.joinToString(" · ").ifBlank { "거래량 · 비교 종목 · 시간 지정" }, "advanced_open") { expanded = !expanded }
    if (expanded && !draft.grouped) {
        Surface(Modifier.fillMaxWidth().padding(top = 9.dp), shape = fieldShape) {
            Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(9.dp)) {
                Note("입력한 조건을 모두 만족해야 해요. 빈칸은 무시해요.")
                if (!draft.movement) {
                    Entry("목표가 유지 시간 · 초", a.hold, "hold_seconds", KeyboardType.Number) { change(a.copy(hold = it)) }
                    Note("1~3600초 · 조건에서 벗어난 체결이 나오면 다시 세요.")
                }
                if (draft.movement && a.anchor == "open_gap") Note("개장 갭에는 직전 10분 거래량을 비교할 수 없어요.")
                else {
                    Entry("거래량 배수", a.volume, "volume_multiple") { change(a.copy(volume = it)) }
                    Note("최근 5분 거래량이 그 직전 5분의 몇 배 이상인지 비교해요. 끊김 없이 10분의 관측이 필요해요.")
                }
                HorizontalDivider()
                ToggleLine("비교 종목도 함께 움직일 때", a.usePeer, "peer_enable") { change(a.copy(usePeer = it)) }
                if (a.usePeer) {
                    Entry("비교 티커", a.peer, "peer_symbol", KeyboardType.Ascii) { change(a.copy(peer = it)) }
                    ChoiceGroup(listOf("rise" to "급등", "fall" to "급락"), a.peerDirection, "peer_direction") {
                        change(a.copy(peerDirection = it))
                    }
                    Entry("비교 종목 변동률 · %", a.peerPercent, "peer_percent") { change(a.copy(peerPercent = it)) }
                    Note("비교 종목의 5분 ${if (a.peerDirection == "rise") "최저가" else "최고가"} 대비예요. 5초 내 체결이 있어야 해요.")
                }
                HorizontalDivider()
                ToggleLine("한 번만 시간 지정", a.limited, "limit_enable") {
                    change(if (it) a.tonight(System.currentTimeMillis()) else a.copy(startAt = null, endAt = null))
                }
                if (a.startAt != null && a.endAt != null) {
                    Note("기기 시각 · 시작 포함, 종료 제외")
                    ChooseTime(a.startAt, "시작", "start_at") { change(a.copy(startAt = it)) }
                    ChooseTime(a.endAt, "종료", "end_at") { change(a.copy(endAt = it)) }
                    if (ExchangeTime.next(System.currentTimeMillis()) != null)
                        TextButton(onClick = { change(a.tonight(System.currentTimeMillis())) }, modifier = Modifier.testTag("tonight")) {
                            Text("이번 미국 정규장에 맞추기")
                        }
                    Note("시간이 지나도 이미 울리는 알람은 직접 꺼야 해요.")
                }
            }
        }
    }
    if (invalid != null && (submitted || (draft.errors(true).valid && a != AdvancedDraft())))
        Note(invalid.message ?: "추가 조건을 확인해 주세요.", Modifier.padding(top = 10.dp), error = true)
    Spacer(Modifier.height(12.dp))
    DetailRow(Mark.Rise, "20거래일 미리 보기", "PC에 저장된 체결로 계산", "simulate_open", onSimulation)
}
