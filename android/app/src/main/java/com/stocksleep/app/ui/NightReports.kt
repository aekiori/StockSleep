package com.stocksleep.app.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.core.AlarmState
import com.stocksleep.app.core.NoticeState
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import com.stocksleep.app.network.*
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.TimeoutCancellationException

private fun stamp(value: Long) = DateTimeFormatter.ofPattern("MM.dd HH:mm:ss.SSS").format(
    Instant.ofEpochMilli(value).atZone(ZoneId.systemDefault()))

private fun duration(value: Long?): String {
    if (value == null) return "미확인"
    if (value in 1..999) return "1초 미만"
    val seconds = value / 1000
    val hours = seconds / 3600
    val minutes = (seconds % 3600) / 60
    return listOfNotNull("${hours}시간".takeIf { hours > 0 }, "${minutes}분".takeIf { minutes > 0L }, "${seconds % 60}초")
        .joinToString(" ")
}

internal fun sendLabel(status: String) = when (status) {
    "acknowledged" -> "PC가 기기 응답 확인"
    "retracted" -> "시세 정정"
    "invalidated" -> "규칙 변경으로 무효"
    "accepted" -> "FCM 접수"
    "pending" -> "발송 대기"
    "sending" -> "발송 중"
    "dismissed" -> "해제"
    "received" -> "기기 수신"
    "playback_requested" -> "재생 요청"
    "playback_failed" -> "재생 실패"
    "suppressed" -> "수신 억제"
    "expired" -> "전송 기한 만료"
    "failed" -> "발송 실패"
    "recorded" -> "PC에 기록"
    else -> "상태 미확인"
}

@Composable internal fun MorningScreen(app: StockSleepApp, back: () -> Unit) {
    var epoch by remember { mutableIntStateOf(0) }
    var report by remember { mutableStateOf<MorningReport?>(null) }
    var error by remember { mutableStateOf("") }
    LaunchedEffect(epoch) {
        error = ""
        report = null
        try { report = app.night.report() }
        catch (e: CancellationException) { throw e }
        catch (e: Exception) { error = nightError(e) }
    }
    val state by app.repository.snapshot.collectAsStateWithLifecycle()
    MorningContent(report, state, error, { epoch++ }, back)
}

@Composable internal fun MorningContent(
    data: MorningReport?, state: AlarmState, error: String, retry: () -> Unit, back: () -> Unit
) {
    PageLayout {
        PageBar("아침 리포트", back, "morning_back") {
            RoundAction(Mark.Refresh, "리포트 새로고침", "morning_retry") { retry() }
        }
        LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(top = 8.dp, bottom = 28.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp)) {
            if (data == null) item {
                if (error.isEmpty()) WaitLine("PC 관측 내역 확인 중") else Note(error, error = true)
            } else if (data.id == null) item {
                Panel("아직 취침 기록이 없어요") { Note("취침 점검에서 기록을 시작하면 최근 결과가 여기에 보여요.") }
            } else {
                item {
                    Panel(if (data.active) "기록 중 · 중간 결과" else "최근 취침 기록") {
                        if (data.test) Note("시험 데이터", error = true)
                        data.start?.let { Note("${time(it)}부터 ${data.end?.let(::time) ?: "현재까지"}") }
                        Reading("기록 시간", duration(data.elapsed))
                        Reading("정규장 구간", duration(data.marketMs))
                        Reading("확인된 공백", duration(data.gap) + (data.gapCount?.let { " · ${it}건" } ?: ""))
                        if (data.truncated) Note("내역이 많아 일부만 표시해요.", error = true)
                        if (data.journalError) Note("PC 기록 오류가 있어요. 누락된 관측이 있을 수 있어요.", error = true)
                        Note("공백과 부분 관측 구간은 조건 도달 여부를 확정할 수 없어요. 공백이 0이어도 전체 시장 체결을 보장하지 않아요.")
                    }
                }
                item { Text("알람별 관측", style = fonts.titleLarge) }
                if (data.rules.isEmpty()) item { Note("관측한 알람이 없어요.") }
                items(data.rules) { row ->
                    Panel("${row.symbol}  ·  ${actionName(row.action)}") {
                        if (row.rows.isEmpty()) Text(row.condition.description(), style = fonts.bodyLarge)
                        else row.rows.forEachIndexed { i, condition ->
                            Text("${i + 1}. ${condition.description()}", style = fonts.bodyLarge,
                                color = if (row.winner == i + 1) palette.primary else palette.onSurface)
                            if (condition.movement) Reading(if (condition.direction == "rise") "최대 상승" else "최대 하락",
                                row.moves[i]?.let { "$it%" } ?: "비교 자료 없음")
                        }
                        Reading("관측 체결", "${row.samples}건 · " + when {
                            row.samples == 0L -> "자료 없음"
                            row.partial -> "부분 관측"
                            else -> "구간 관측"
                        })
                        Reading("최저가", row.low?.let { "$$it" } ?: "미확인")
                        Reading("최고가", row.high?.let { "$$it" } ?: "미확인")
                        if (row.rows.isEmpty() && row.condition.movement) Reading(if (row.condition.direction == "rise") "최대 상승" else "최대 하락",
                            row.maxMove?.let { "$it%" } ?: "비교 자료 없음")
                        Reading("감지", when {
                            row.winner != null -> "조건 ${row.winner}번 도달"
                            row.triggered -> "도달 기록 있음"
                            row.partial || row.samples == 0L || data.journalError -> "도달 기록 미확인"
                            else -> "관측 중 미감지"
                        })
                    }
                }
                item { Text("전달 내역", style = fonts.titleLarge) }
                if (data.events.isEmpty()) item { Note("확인된 이벤트가 없어요.") }
                else item { Note("기기 시각과 PC 시각에는 차이가 있을 수 있어요. PC 응답 확인에는 통신 지연이 포함돼요. 재생 시작은 실제 청취와 달라요.") }
                items(data.events) { event ->
                    Panel("${event.symbol}  ·  $${event.price}") {
                        Note("${actionName(event.action)} · ${sendLabel(event.state)}")
                        event.winner?.let { Reading("먼저 맞은 조건", "${it}번") }
                        Reading("체결", stamp(event.market))
                        Reading("PC 감지", stamp(event.detected))
                        if (event.action != "record") {
                            Reading("FCM 접수", event.accepted?.let(::stamp) ?: "미확인")
                            val local = event.phoneReceipt(state.events, data.test)
                            local?.let { Reading("폰 수신", stamp(it.receivedAt)) }
                            if (local == null) Reading("PC 수신 확인", event.received?.let(::stamp) ?: "미확인")
                            event.suppressed?.let { Reading("PC 억제 확인", stamp(it)) }
                            if (event.action == "notify") {
                                val notice = local?.noticeAt(System.currentTimeMillis())
                                Reading("폰 일반 알림", when (notice) {
                                    NoticeState.Posted -> "게시 요청 완료 · 표시 여부 미확인"
                                    NoticeState.Pending -> "게시 대기"
                                    NoticeState.Blocked -> "게시 실패 · 알림 설정 확인 필요"
                                    NoticeState.Expired -> "게시 전 기한 만료"
                                    NoticeState.Cancelled -> "알람 변경으로 게시 취소"
                                    null -> "게시 미확인"
                                }, notice == NoticeState.Blocked || notice == NoticeState.Expired)
                            }
                            if (event.action == "ring") {
                                if (local != null && local.playbackRequestedAt > 0) Reading("폰 재생 요청", stamp(local.playbackRequestedAt))
                                else Reading("PC 재생 요청 확인", event.requested?.let(::stamp) ?: "미확인")
                                Reading("폰 재생 시작", local?.audioStartedAt?.takeIf { it > 0 }?.let(::stamp) ?: "미확인")
                                event.failed?.let { Reading("PC 실패 확인", stamp(it), true) }
                                if (local?.dismissedAt != null) Reading("폰 직접 해제", stamp(local.dismissedAt))
                                else {
                                    Reading("폰 직접 해제", "시각 미확인")
                                    event.dismissed?.let { Reading("PC 해제 확인", stamp(it)) }
                                }
                            }
                        }
                        event.retracted?.let { Reading("시세 정정", time(it), true) }
                    }
                }
                if (data.gaps.isNotEmpty()) item { Text("관측 공백", style = fonts.titleLarge) }
                items(data.gaps) { gap ->
                    Panel(gap.symbol + " · " + when (gap.reason) {
                        "stream_disconnected", "transport_disconnected" -> "시세 연결 끊김"
                        "restart", "process_restart" -> "PC 감시 재시작"
                        else -> "관측 중단"
                    }) {
                        Note("${time(gap.from)} – ${gap.to?.let(::time) ?: "복구 시각 미확인"}")
                    }
                }
            }
        }
    }
}

@Composable internal fun SimulationScreen(app: StockSleepApp, draft: AlarmDraft, back: () -> Unit) {
    var epoch by remember { mutableIntStateOf(0) }
    var results by remember(draft) { mutableStateOf<List<Simulation>?>(null) }
    var error by remember { mutableStateOf("") }
    val plan = remember(draft, epoch) { runCatching { draft.plan(System.currentTimeMillis()) }.getOrNull() }
    LaunchedEffect(draft, epoch) {
        results = null
        error = ""
        if (plan == null) { error = "시간과 입력 조건을 다시 확인해 주세요."; return@LaunchedEffect }
        try { results = app.night.simulate(plan) }
        catch (e: TimeoutCancellationException) { error = nightError(e) }
        catch (e: CancellationException) { throw e }
        catch (e: Exception) { error = nightError(e) }
    }
    PageLayout {
        PageBar("최근 20거래일", back, "simulation_back")
        Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(vertical = 12.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp)) {
            Text(draft.symbol.uppercase(), style = fonts.headlineLarge)
            Note("종료된 미국 정규장에 PC가 저장한 체결만 사용해요. 하루 한 번 켰다고 가정해 첫 감지를 세요. 저장하거나 알림을 보내지 않아요.")
            if (draft.advanced.limited) Note("지정한 시간대는 미국 동부 시각 기준으로 각 거래일에 맞춰요.")
            if (error.isNotEmpty()) {
                Note(error, error = true)
                TextButton(onClick = { epoch++ }, modifier = Modifier.testTag("simulation_retry")) { Text("다시 계산") }
            } else if (results == null) WaitLine("체결 기록 계산 중 · 최대 3분")
            results?.forEachIndexed { i, sim ->
                val condition = plan!!.stages[i]
                Panel(actionName(condition.options?.action)) {
                    if (sim.test) Note("시험 데이터", error = true)
                    if (plan.grouped) {
                        Note("먼저 맞은 조건 하나만 반영해요.")
                        plan.rows.forEachIndexed { index, c -> Text("${index + 1}. ${c.description()}", style = fonts.bodyLarge) }
                    } else Text(condition.description(), style = fonts.bodyLarge)
                    Text(if (sim.observed == 0L) "관측 자료 없음" else "관측 ${sim.observed}일 중 ${sim.triggered}일 감지",
                        style = fonts.titleLarge, color = palette.primary)
                    Note("구간 관측 ${sim.complete}일 · 부분 관측 ${sim.partial}일 · 자료 없음 ${sim.missing}일")
                    sim.peakHour?.let { Note("가장 자주 감지된 시간은 미국 동부 ${it}시대예요.") }
                    if (sim.observed > 0 && sim.alternatives.isNotEmpty()) {
                        HorizontalDivider()
                        Text("조건을 바꾸면", style = fonts.titleMedium)
                        sim.alternatives.forEach { (value, hits) -> Reading(value, "${hits}일 감지") }
                    }
                    Note("자료가 없는 날은 미감지로 세지 않아요. 부분 관측은 누락 가능성이 있어요.")
                    var expanded by remember { mutableStateOf(false) }
                    TextButton(onClick = { expanded = !expanded }) { Text(if (expanded) "접기" else "거래일별 결과") }
                    if (expanded) sim.days.forEach { day ->
                        Reading(day.date, when {
                            day.samples == 0L -> "자료 없음"
                            day.triggered -> (day.winner?.let { "조건 ${it}번" } ?: "감지") + day.first?.let { " · ${shortTime(it)}" }.orEmpty()
                            day.partial -> "부분 관측"
                            else -> "관측 중 미감지"
                        })
                    }
                }
            }
            Note("거래일은 미국 동부 날짜, 감지 시각은 휴대폰 현지 시각이에요.")
            PrimaryAction("조건으로 돌아가기", "simulation_done", onClick = back)
        }
    }
}
