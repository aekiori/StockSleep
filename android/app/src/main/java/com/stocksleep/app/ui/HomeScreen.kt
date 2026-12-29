package com.stocksleep.app.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.*
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.stocksleep.app.core.AlarmRule
import com.stocksleep.app.core.condition
import com.stocksleep.app.core.AlarmCondition
import com.stocksleep.app.core.description
import com.stocksleep.app.core.grouped

@Composable
fun HomeScreen(
    state: HomeState, onAdd: () -> Unit, onEdit: (AlarmRule) -> Unit,
    onToggle: (AlarmRule, Boolean) -> Unit, onSettings: () -> Unit, onRetry: () -> Unit,
    listState: LazyListState = rememberLazyListState(), notice: String = "",
    onNight: () -> Unit = {}, onMorning: () -> Unit = {}
) {
    PageLayout {
        BoxWithConstraints(Modifier.weight(1f).fillMaxWidth()) {
            val emptyMinHeight = maxHeight * 0.58f
            LazyColumn(state = listState, modifier = Modifier.fillMaxSize().testTag("alarm_list"),
                contentPadding = PaddingValues(bottom = 12.dp)) {
                item(key = "header") {
                    Row(Modifier.fillMaxWidth().padding(top = 12.dp), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween) {
                        Box(Modifier.weight(1f)) { Brand() }
                        Box {
                            RoundAction(Mark.Gear, "설정", "setup_open", onClick = onSettings)
                            if (state.missingPermissions > 0 || state.link == LinkState.Unpaired)
                                Box(Modifier.align(Alignment.TopEnd).padding(3.dp).size(9.dp).background(palette.primary, CircleShape))
                        }
                    }
                    Text("내 알람", style = fonts.headlineLarge, modifier = Modifier.padding(top = 24.dp)
                        .semantics { heading() })
                    ConnectionLine(state, onSettings, onRetry)
                    if (state.storageError.isNotBlank()) Note(state.storageError, Modifier.padding(top = 6.dp), error = true)
                    Surface(shape = fieldShape, color = palette.surface, modifier = Modifier.fillMaxWidth().padding(top = 5.dp)) {
                        BoxWithConstraints(Modifier.fillMaxWidth()) {
                            val room = maxWidth.value / LocalDensity.current.fontScale
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                listOf(Triple(Mark.Moon, "취침 점검", onNight), Triple(Mark.Rise, "아침 리포트", onMorning)).forEachIndexed { i, (icon, label, open) ->
                                    if (i == 1) VerticalDivider(Modifier.height(21.dp))
                                    TextButton(onClick = open, contentPadding = PaddingValues(horizontal = 5.dp, vertical = 8.dp),
                                        modifier = Modifier.weight(1f).heightIn(min = 53.dp)
                                            .testTag(if (i == 0) "night_open" else "morning_open")) {
                                        if (room >= 250f) {
                                            Glyph(icon, 19.dp, palette.primary)
                                            Spacer(Modifier.width(7.dp))
                                        }
                                        Text(if (room < 188f) label.replace(" ", "\n") else label,
                                            textAlign = TextAlign.Center, style = fonts.labelLarge)
                                    }
                                }
                            }
                        }
                    }
                    Spacer(Modifier.height(18.dp))
                }
                if (state.items.isEmpty() && state.storageError.isBlank()) {
                    item(key = "empty") {
                        Column(Modifier.heightIn(min = emptyMinHeight).fillMaxWidth(),
                            horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.Center) {
                            EmptySky()
                            Text("아직 알람이 없어요", style = fonts.titleLarge, textAlign = TextAlign.Center,
                                modifier = Modifier.padding(top = 19.dp))
                            Text("관심 있는 종목의 목표가나\n급등·급락 알람을 추가해 보세요.", style = fonts.bodyMedium,
                                color = palette.onSurfaceVariant, textAlign = TextAlign.Center,
                                modifier = Modifier.padding(top = 9.dp))
                        }
                    }
                }
                items(state.items, key = { "rule-" + it.rule.id }) { item ->
                    RuleCard(item, { onEdit(item.rule) }, { onToggle(item.rule, it) })
                    Spacer(Modifier.height(15.dp))
                }
            }
        }
        if (notice.isNotBlank()) {
            Surface(shape = fieldShape, color = palette.onSurface, modifier = Modifier.fillMaxWidth()
                .testTag("form_notice").semantics { liveRegion = LiveRegionMode.Polite }) {
                Text(notice, color = palette.surface, style = fonts.bodyMedium, modifier = Modifier.padding(15.dp))
            }
        }
        Box(Modifier.padding(top = 12.dp, bottom = 17.dp)) {
            PrimaryAction("알람 추가", "rule_add", state.storageError.isBlank(), Mark.Plus, onClick = onAdd)
        }
    }
}

@Composable
private fun ConnectionLine(state: HomeState, onSettings: () -> Unit, onRetry: () -> Unit) {
    val needsSetup = state.link == LinkState.Unpaired || state.link == LinkState.NoDevice
    val headline = when {
        state.activeCount > 0 -> "${state.activeCount}개 감시 중"
        state.link == LinkState.Waiting && !state.anyEnabled -> "서버 연결됨"
        state.link == LinkState.Ready && state.anyEnabled -> "감시 확인 필요"
        else -> state.link.label
    }
    Row(Modifier.fillMaxWidth().heightIn(min = 48.dp), verticalAlignment = Alignment.CenterVertically) {
        Box(Modifier.size(7.dp).background(if (state.activeCount > 0) palette.primary else palette.outline, CircleShape))
        Spacer(Modifier.width(8.dp))
        Text(headline, style = fonts.bodyMedium, fontWeight = FontWeight.Medium, modifier = Modifier.weight(1f)
            .testTag("monitoring_status"), color = if (state.activeCount > 0) palette.primary else palette.onSurfaceVariant)
        if (needsSetup) TextButton(onClick = onSettings, modifier = Modifier.testTag("connection_setup")) { Text("연결 설정") }
        else if (state.retry && state.storageError.isBlank())
            TextButton(onClick = onRetry, modifier = Modifier.testTag("sync_now")) {
                Glyph(Mark.Refresh, 16.dp, LocalContentColor.current)
                Spacer(Modifier.width(5.dp))
                Text("재시도")
            }
    }
    if (state.missingPermissions > 0 && state.anyEnabled) {
        Surface(onClick = onSettings, shape = fieldShape, color = palette.primaryContainer, modifier = Modifier
            .fillMaxWidth().padding(bottom = 6.dp).testTag("readiness_review")) {
            Row(Modifier.padding(horizontal = 15.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                Glyph(Mark.Shield, 19.dp, palette.primary)
                Text("수신 설정 ${state.missingPermissions}개 확인", style = fonts.bodyMedium,
                    modifier = Modifier.weight(1f).padding(horizontal = 9.dp))
                Glyph(Mark.Next, 16.dp, palette.primary)
            }
        }
    }
}

@Composable
private fun RuleCard(item: RuleItem, edit: () -> Unit, toggle: (Boolean) -> Unit) {
    val rule = item.rule
    val active = item.status == RuleStatus.Monitoring
    val mark = when (rule.direction) { "rise" -> Mark.Rise; "fall" -> Mark.Fall; "any" -> Mark.Bell; else -> Mark.Target }
    val accent = if (rule.armed) palette.primary else palette.onSurfaceVariant
    val statusColor = when (item.status) {
        RuleStatus.Monitoring -> palette.primary
        RuleStatus.Error, RuleStatus.OffError, RuleStatus.Reached, RuleStatus.NoticeBlocked, RuleStatus.NoticeExpired -> palette.error
        else -> palette.onSurfaceVariant
    }
    Surface(onClick = edit, shape = cardShape, shadowElevation = 1.dp, modifier = Modifier.fillMaxWidth()
        .testTag("rule_edit_${rule.symbol}").semantics { onClick(label = "알람 수정", action = null) }) {
        Column(Modifier.padding(horizontal = 20.dp, vertical = 19.dp)) {
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                Box(Modifier.size(46.dp).background(if (rule.armed) palette.primaryContainer else palette.surfaceVariant,
                    RoundedCornerShape(16.dp)), contentAlignment = Alignment.Center) { Glyph(mark, 25.dp, accent) }
                Column(Modifier.weight(1f).padding(horizontal = 12.dp)) {
                    Text(rule.symbol, fontWeight = FontWeight.Bold, fontSize = 22.sp, lineHeight = 28.sp,
                        letterSpacing = (-0.35).sp)
                    Text(item.status.label, style = fonts.bodySmall, color = statusColor,
                        fontWeight = if (active) FontWeight.SemiBold else FontWeight.Medium,
                        modifier = Modifier.padding(top = 2.dp).testTag("rule_status_${rule.symbol}"))
                }
                Switch(checked = rule.armed, onCheckedChange = toggle,
                    colors = SwitchDefaults.colors(checkedTrackColor = palette.primary,
                        uncheckedTrackColor = palette.outline.copy(alpha = 0.45f),
                        uncheckedBorderColor = androidx.compose.ui.graphics.Color.Transparent,
                        uncheckedThumbColor = palette.surface),
                    modifier = Modifier.testTag("rule_toggle_${rule.symbol}").semantics {
                        contentDescription = "${rule.symbol} ${rule.description()} 알람"
                    })
            }
            Row(Modifier.fillMaxWidth().padding(top = 18.dp), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f).padding(end = 8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    if (rule.grouped) {
                        FlowRow(horizontalArrangement = Arrangement.spacedBy(5.dp)) {
                            Text("먼저 맞은 한 줄", color = accent, style = fonts.bodyMedium)
                            Text("· ${actionName(rule.options?.action)}", color = accent, style = fonts.bodyMedium)
                        }
                        rule.conditions.forEachIndexed { i, c ->
                            Row {
                                Text("${i + 1}.", color = palette.onSurfaceVariant, style = fonts.bodyLarge,
                                    modifier = Modifier.padding(top = 4.dp, end = 6.dp))
                                ConditionLine(c, Modifier.weight(1f))
                            }
                        }
                        if (rule.serverTriggered) Note("다시 켜면 모든 조건을 새로 감시해요.")
                    } else ConditionLine(rule.condition, Modifier.fillMaxWidth())
                }
                Glyph(Mark.Next, 18.dp, palette.outline)
            }
            val extra = listOfNotNull(
                rule.stageGroup?.let { "두 단계 · " + if (rule.options?.action == "notify") "1차" else "2차" },
                rule.options?.action?.takeUnless { rule.grouped }?.let { actionName(it) } ?: "기상 알람".takeIf { rule.stageGroup != null },
                rule.options?.summary()?.takeIf { it.isNotEmpty() },
                rule.options?.holdSeconds?.let { "체결 기준" },
                rule.options?.startAt?.let { "${shortTime(it)} – ${shortTime(rule.options.endAt!!)}" }
            ).joinToString(" · ")
            if (extra.isNotBlank()) {
                FlowRow(Modifier.fillMaxWidth().padding(top = 7.dp).clearAndSetSemantics { contentDescription = extra },
                    horizontalArrangement = Arrangement.spacedBy(3.dp)) {
                    extra.split(" ").forEach { word ->
                        Text(word, style = fonts.bodySmall, color = palette.onSurfaceVariant)
                    }
                }
            }
            if (item.status == RuleStatus.NoticeBlocked)
                Note("알림 권한과 주가 일반 알림 채널을 확인해 주세요. 기한 안에 앱을 다시 열면 재시도해요.", Modifier.padding(top = 7.dp), error = true)
            if (!rule.instrumentValidated && rule.armed && !active)
                Note("직접 입력 · 종목 확인 대기", Modifier.padding(top = 7.dp))
        }
    }
}

// Separate measured phrases keep Korean words together even when Android allows a break at every syllable.
@Composable private fun ConditionLine(condition: AlarmCondition, modifier: Modifier) {
    val number = if (condition.movement) "${condition.changePercent}%" else "$${condition.targetPrice}"
    val suffix = when (condition.direction) {
        "rise" -> "이상 급등"
        "fall" -> "이상 급락"
        "lte" -> "이하"
        else -> "이상"
    }
    FlowRow(modifier.clearAndSetSemantics { contentDescription = condition.description() },
        horizontalArrangement = Arrangement.spacedBy(5.dp)) {
        if (condition.movement) {
            val period = when (condition.options?.anchor) {
                "activation" -> "켜진 뒤"
                "open_gap" -> "개장 갭"
                else -> "${condition.windowMinutes}분"
            }
            Text(period, Modifier.alignByBaseline(), color = palette.onSurfaceVariant, style = fonts.bodyLarge)
            Text("${condition.referenceLabel} 대비", Modifier.alignByBaseline(), color = palette.onSurfaceVariant, style = fonts.bodyLarge)
        } else Text("목표가", Modifier.alignByBaseline(), color = palette.onSurfaceVariant, style = fonts.bodyLarge)
        Text(number, Modifier.alignByBaseline(), fontWeight = FontWeight.Bold,
            fontSize = if (number.length > 12) 17.sp else 19.sp, lineHeight = 27.sp)
        Text(suffix, Modifier.alignByBaseline(), fontWeight = FontWeight.SemiBold, style = fonts.bodyLarge)
    }
}

@Composable private fun EmptySky() {
    val soft = palette.primaryContainer
    val line = palette.primary
    val height = if (LocalDensity.current.fontScale > 1.4f) 76.dp else 112.dp
    Box(Modifier.size(height * 1.75f, height), contentAlignment = Alignment.Center) {
        Canvas(Modifier.fillMaxSize()) {
            scale(size.height / 112f, pivot = Offset.Zero) {
                drawCircle(soft, radius = 53f, center = Offset(98f, 56f))
                fun sparkle(x: Float, y: Float, r: Float) {
                    drawLine(line, Offset(x - r, y), Offset(x + r, y), 2f, StrokeCap.Round)
                    drawLine(line, Offset(x, y - r), Offset(x, y + r), 2f, StrokeCap.Round)
                }
                sparkle(44f, 31f, 4f); sparkle(145f, 12f, 3f); sparkle(164f, 55f, 5f)
                drawCircle(line.copy(alpha = .5f), 2f, Offset(29f, 56f))
                drawCircle(line.copy(alpha = .5f), 2f, Offset(133f, 97f))
                val path = Path().apply {
                    moveTo(10f, 91f); cubicTo(46f, 88f, 51f, 75f, 77f, 84f)
                    cubicTo(121f, 99f, 139f, 63f, 186f, 79f)
                }
                drawPath(path, line.copy(alpha = .35f), style = Stroke(1.6f, cap = StrokeCap.Round))
            }
        }
        Box(Modifier.offset(y = -height / 19)) { Glyph(Mark.Moon, height * .53f, line) }
    }
}
