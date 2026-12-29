package com.stocksleep.app.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.alarm.AlarmService
import com.stocksleep.app.core.AlarmEvent
import com.stocksleep.app.network.*
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.math.BigDecimal
import java.math.MathContext

internal data class PlotPoint(val x: Float, val y: Float)

// Subtract in decimal before converting to a display coordinate, even when prices differ only at the last digit.
internal fun plot(points: List<PricePoint>): List<PlotPoint> {
    if (points.isEmpty()) return emptyList()
    val prices = points.map { it.price.toBigDecimal() }
    val low = prices.min()
    val range = prices.max() - low
    val span = points.last().at - points.first().at
    return points.mapIndexed { i, p ->
        val x = if (points.size == 1) 0.5f else if (span == 0L) i.toFloat() / points.lastIndex
            else (p.at - points.first().at).toFloat() / span
        val y = if (range.signum() == 0) .5f else (prices[i] - low).divide(range, MathContext.DECIMAL64).toFloat()
        PlotPoint(x, y)
    }
}

@Composable private fun PriceChart(points: List<PricePoint>, large: Boolean) {
    if (points.isEmpty()) { Note("표시할 체결이 없어요."); return }
    val coords = remember(points) { plot(points) }
    val ink = palette.primary
    val dim = palette.outlineVariant
    val low = points.minBy { it.price.toBigDecimal() }.price
    val high = points.maxBy { it.price.toBigDecimal() }.price
    val label = "관측 구간 최저 $low, 최고 $high USD"
    if (large) Note(label)
    Canvas(Modifier.fillMaxWidth().height(if (large) 190.dp else 74.dp)
        .padding(horizontal = 5.dp, vertical = 8.dp).semantics { contentDescription = label }) {
        fun coordinate(p: PlotPoint) = Offset(p.x * size.width, (1f - p.y) * size.height)
        for (i in 0..2) {
            val y = i * size.height / 2
            drawLine(dim, Offset(0f, y), Offset(size.width, y), 1.dp.toPx())
        }
        coords.zipWithNext().forEach { (a, b) ->
            drawLine(ink, coordinate(a), coordinate(b), 2.dp.toPx(), StrokeCap.Round)
        }
        drawCircle(ink, 4.dp.toPx(), coordinate(coords.last()))
    }
    if (large) {
        Reading(shortTime(points.first().at), "USD ${points.first().price}")
        Reading(shortTime(points.last().at), "USD ${points.last().price}")
        Note("감지 시각까지 최대 10분 · 5초 구간 표본을 연결했어요.")
    }
}

@Composable internal fun RingContext(app: StockSleepApp, event: AlarmEvent) {
    var expanded by remember(event) { mutableStateOf(false) }
    var result by remember(event) { mutableStateOf<PriceContext?>(null) }
    var failure by remember(event) { mutableStateOf("") }
    var retry by remember(event) { mutableIntStateOf(0) }
    var ready by remember(event) { mutableStateOf(false) }
    LaunchedEffect(event, retry) {
        // A restored timestamp alone does not authorize fetching before the current player is running.
        while (!AlarmService.isAudioPlaying()) delay(250)
        ready = true
        failure = ""
        try { result = app.night.context(event) }
        catch (e: CancellationException) { throw e }
        catch (e: Exception) { failure = nightError(e) }
    }
    if (!ready) return
    Surface(Modifier.fillMaxWidth().padding(top = 8.dp), shape = cardShape) {
        Column(Modifier.padding(horizontal = if (expanded) 13.dp else 22.dp, vertical = 14.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = androidx.compose.ui.Alignment.CenterVertically) {
                Text("감지 전 흐름", Modifier.weight(1f), style = fonts.titleMedium)
                TextButton(onClick = { expanded = !expanded }, modifier = Modifier.testTag("context_detail")) {
                    Text(if (expanded) "접기" else "자세히")
                }
            }
            val data = result
            if (data != null) {
                PriceChart(data.points, expanded)
                Reading("5분 전 대비", data.change?.let { "$it%" } ?: "자료 부족")
                Reading("5분 거래량", data.volume?.let { "직전 대비 ${it}배" } ?: "자료 부족")
                if (data.partial) Note("일부 구간만 관측됐어요.")
                if (expanded) {
                    HorizontalDivider()
                    Text("비교 종목 · 5분 전 대비", style = fonts.titleMedium)
                    if (data.peers.isEmpty()) Note("현재 비교 가능한 종목 자료가 없어요.")
                    data.peers.forEach { peer ->
                        Reading(peer.symbol, peer.change?.let { "$it%" } ?: "비교 자료 부족")
                        peer.asOf?.let { Note("마지막 체결 ${time(it)}") }
                    }
                }
            } else if (failure.isNotEmpty()) {
                Note(failure)
                TextButton(onClick = { retry++ }) { Text("차트 다시 확인") }
            } else WaitLine("관측 자료 불러오는 중")
            if (expanded) FilingsButton(app, event)
        }
    }
}

@Composable private fun FilingsButton(app: StockSleepApp, event: AlarmEvent) {
    val scope = rememberCoroutineScope()
    var busy by remember(event) { mutableStateOf(false) }
    var filings by remember(event) { mutableStateOf<Filings?>(null) }
    var failure by remember(event) { mutableStateOf(false) }
    HorizontalDivider()
    TextButton(enabled = !busy, modifier = Modifier.testTag("recent_filings"), onClick = {
        if (!busy) {
            busy = true
            failure = false
            scope.launch {
                try { filings = app.night.filings(event) }
                catch (e: CancellationException) { throw e }
                catch (_: Exception) { failure = true; filings = null }
                finally { busy = false }
            }
        }
    }) { Text(if (busy) "공시 확인 중" else "최근 공시") }
    Note("누르면 PC에서 미국 SEC 공개 자료를 조회해요. 공시와 가격 변동의 인과관계는 확인할 수 없어요.")
    if (failure) Note("조회 실패", error = true)
    filings?.let { data ->
        when (data.status) {
            "not_configured" -> Note("PC SEC 연락처 설정 필요")
            "no_match" -> Note("조회된 최근 공시 없음")
            "unavailable" -> Note("조회 실패")
            "ok" -> data.items.forEach {
                Text("${it.date}  ·  ${it.form}", style = fonts.labelLarge)
                Note(it.summary)
            }
        }
    }
}
