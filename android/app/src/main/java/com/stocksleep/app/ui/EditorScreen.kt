package com.stocksleep.app.ui

import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.*
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.stocksleep.app.core.Instrument
import com.stocksleep.app.core.MAX_CONDITIONS
import com.stocksleep.app.core.description
import kotlinx.coroutines.launch

@Composable
fun EditorScreen(
    state: EditorState, onDraft: (AlarmDraft) -> Unit, onSearch: () -> Unit,
    onSelect: (Instrument) -> Unit, onSound: () -> Unit, onClose: () -> Unit,
    onSave: () -> Unit, onDelete: () -> Unit, scroll: ScrollState = rememberScrollState(),
    onSimulation: () -> Unit = {}
) {
    val draft = state.draft
    val editing = draft.id != null
    val existing = state.existing?.rule
    val errors = draft.errors(state.submitted)
    val focus = LocalFocusManager.current
    val scope = rememberCoroutineScope()
    var confirmDelete by remember { mutableStateOf(false) }
    var showHelp by rememberSaveable { mutableStateOf(false) }
    val tickerFocus = remember { FocusRequester() }
    val rowFocus = remember { List(MAX_CONDITIONS) { RowFocus() } }
    val submit = {
        focus.clearFocus()
        onSave()
        val problems = draft.errors(submitted = true)
        when {
            problems.symbol != null -> tickerFocus.requestFocus()
            problems.price != null -> rowFocus[0].amount.requestFocus()
            problems.minutes != null -> rowFocus[0].period.requestFocus()
            problems.percent != null -> rowFocus[0].percent.requestFocus()
            problems.otherRow != null -> {
                val index = problems.otherRow - 1
                val invalid = draft.rows[index].draft().errors(true, includeSymbol = false)
                val fields = rowFocus[index]
                when {
                    invalid.price != null -> fields.amount
                    invalid.minutes != null -> fields.period
                    else -> fields.percent
                }.requestFocus()
            }
            else -> Unit
        }
        Unit
    }
    val search = {
        focus.clearFocus()
        if (draft.symbol.isNotBlank() && state.search.pending == null) {
            onSearch()
            scope.launch { scroll.animateScrollTo(0) }
        }
    }
    val action: @Composable () -> Unit = {
        Column(Modifier.padding(top = 10.dp, bottom = 16.dp)) {
            if (state.error.isNotBlank()) Note(state.error, Modifier.testTag("form_notice")
                .padding(bottom = 9.dp).semantics { liveRegion = LiveRegionMode.Polite }, error = true)
            if (editing && existing?.armed == false)
                Note("수정해도 꺼진 상태로 유지돼요.", Modifier.padding(bottom = 8.dp))
            PrimaryAction(if (editing) "수정 저장" else if (draft.advanced.staged) "알람 2개 저장" else "알람 저장", "rule_save",
                enabled = state.usable && (!editing || existing != null), onClick = submit)
        }
    }
    PageLayout {
        BoxWithConstraints(Modifier.fillMaxSize()) {
            val largeText = LocalDensity.current.fontScale > 1.3f
            val compact = maxHeight < 470.dp || (largeText && maxHeight < 640.dp)
            val stack = maxWidth < 285.dp || largeText
            val header: @Composable () -> Unit = {
                PageBar(if (editing) "알람 수정" else "알람 추가", onClose, "editor_close", close = true) {
                    if (existing != null) RoundAction(Mark.Trash, "알람 삭제", "rule_delete_${existing.symbol}",
                        tint = palette.error) { focus.clearFocus(); confirmDelete = true }
                }
            }
            Column(Modifier.fillMaxSize()) {
                if (!compact) header()
                Column(Modifier.weight(1f).verticalScroll(scroll).padding(bottom = 12.dp)) {
                    if (compact) header()
                    FieldHeading("종목", top = 15)
                    OutlinedTextField(
                        value = draft.symbol, onValueChange = { onDraft(draft.typed(it)) },
                        placeholder = { Text("티커 또는 종목명", style = fonts.bodyLarge) },
                        textStyle = fonts.titleLarge, singleLine = true, isError = errors.symbol != null && state.submitted,
                        shape = fieldShape, colors = inputColors(),
                        modifier = Modifier.fillMaxWidth().testTag("symbol_input").focusRequester(tickerFocus)
                            .semantics { contentDescription = "종목 검색 또는 티커 직접 입력" },
                        keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters,
                            autoCorrectEnabled = false, imeAction = ImeAction.Search),
                        keyboardActions = KeyboardActions(onSearch = { search() }),
                        trailingIcon = {
                            TextButton(onClick = search, enabled = draft.symbol.isNotBlank() && state.search.pending == null,
                                modifier = Modifier.testTag("symbol_search").padding(end = 4.dp)) {
                                if (state.search.pending != null) {
                                    CircularProgressIndicator(Modifier.size(19.dp).semantics { contentDescription = "검색 중" },
                                        strokeWidth = 2.dp)
                                } else {
                                    Glyph(Mark.Search, 18.dp, LocalContentColor.current)
                                    if (!stack) { Spacer(Modifier.width(5.dp)); Text("검색") }
                                }
                            }
                        }
                    )
                    if (state.search.results.isNotEmpty()) {
                        Surface(Modifier.fillMaxWidth().padding(top = 7.dp), shape = fieldShape) {
                            Column {
                                state.search.results.forEach { item ->
                                    Surface(onClick = { focus.clearFocus(); onSelect(item) }, modifier = Modifier
                                        .fillMaxWidth().testTag("search_pick_${item.symbol}")) {
                                        Column(Modifier.padding(horizontal = 18.dp, vertical = 12.dp)) {
                                            Text(item.symbol, style = fonts.titleMedium)
                                            Note("${item.name} · ${item.exchange}")
                                        }
                                    }
                                }
                            }
                        }
                    }
                    if (state.submitted && errors.symbol != null)
                        FieldError(if (draft.symbol.isBlank()) errors.symbol else "검색 결과를 선택하거나 영문 티커를 입력해 주세요.")
                    else if (state.search.note.isNotEmpty()) Note(state.search.note, Modifier.padding(top = 7.dp))
                    else if (state.search.results.isEmpty() && state.search.pending == null) {
                        Note(when {
                            draft.validated -> draft.selectedName.ifBlank { "서버에서 확인한 종목" }
                            draft.symbol.isBlank() -> "미국 주식 · 티커로 바로 저장할 수 있어요."
                            errors.symbol != null -> "종목명으로 검색한 뒤 결과에서 선택해 주세요."
                            else -> "직접 입력한 티커는 저장 후 서버에서 확인해요."
                        }, Modifier.padding(start = 3.dp, top = 7.dp))
                    }
                    FieldHeading("알림 조건")
                    if (draft.grouped) {
                        Note("먼저 맞은 한 줄만 감지해요.\n동시에 맞으면 위쪽 줄이 우선이에요.",
                            Modifier.padding(bottom = 12.dp))
                    }
                    draft.rows.forEachIndexed { i, row ->
                        val item = if (draft.grouped) row.draft() else draft
                        val problems = item.errors(state.submitted, includeSymbol = false)
                        val tag = if (i == 0) "" else "row_${i + 1}_"
                        val controls: @Composable () -> Unit = {
                            ConditionFields(item, problems, draft.grouped, tag, rowFocus[i], stack) { updated ->
                                onDraft(if (draft.grouped) draft.updateRow(i, updated.firstRow) else updated)
                            }
                        }
                        if (!draft.grouped) controls() else {
                            Surface(Modifier.fillMaxWidth().padding(bottom = 12.dp).testTag("condition_${i + 1}"),
                                shape = cardShape, color = palette.surface) {
                                Column(Modifier.padding(horizontal = 14.dp, vertical = 10.dp)) {
                                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                                        Text("조건 ${i + 1}", Modifier.weight(1f), style = fonts.titleMedium)
                                        if (i > 0) TextButton(onClick = {
                                            focus.clearFocus()
                                            onDraft(draft.moveEarlier(i))
                                        }, modifier = Modifier.testTag("condition_up_${i + 1}")) { Text("위로") }
                                        IconButton(onClick = {
                                            focus.clearFocus()
                                            onDraft(draft.removeRow(i))
                                        }, modifier = Modifier.testTag("condition_remove_${i + 1}")
                                            .semantics { contentDescription = "조건 ${i + 1} 제거" }) {
                                            Glyph(Mark.Close, 19.dp, palette.onSurfaceVariant)
                                        }
                                    }
                                    controls()
                                    Note(item.summary(forGroup = true), Modifier.padding(vertical = 10.dp))
                                }
                            }
                        }
                    }
                    if (draft.groupAllowed && draft.rows.size < MAX_CONDITIONS) {
                        OutlinedButton(onClick = {
                            focus.clearFocus()
                            onDraft(draft.addCondition())
                        }, modifier = Modifier.fillMaxWidth().padding(top = 10.dp).heightIn(min = 50.dp)
                            .testTag("condition_add"), shape = fieldShape) {
                            Glyph(Mark.Plus, 18.dp, LocalContentColor.current)
                            Spacer(Modifier.width(6.dp))
                            Text("조건 한 줄 추가")
                        }
                    } else if (draft.grouped) Note("한 알람에 조건을 최대 8개까지 넣을 수 있어요.")
                    else if (!draft.stageMember) Note("최근 N분 또는 목표가에서 고급 조건과 두 단계를 끄면 여러 줄을 추가할 수 있어요.",
                        Modifier.padding(top = 10.dp))
                    if (!draft.grouped) Surface(onClick = { showHelp = !showHelp }, color = Color.Transparent, shape = fieldShape,
                        modifier = Modifier.fillMaxWidth().padding(top = 6.dp).testTag("condition_help")
                            .semantics { stateDescription = if (showHelp) "설명 펼침" else "설명 접힘" }) {
                        Column(Modifier.padding(vertical = 12.dp, horizontal = 3.dp)) {
                            Row(horizontalArrangement = Arrangement.spacedBy(9.dp), verticalAlignment = Alignment.CenterVertically) {
                                Glyph(Mark.Info, 18.dp, palette.primary)
                                Text(draft.summary(), color = palette.primary, style = fonts.bodyMedium,
                                    fontWeight = FontWeight.Medium, modifier = Modifier.weight(1f).testTag("condition_summary"))
                                Glyph(if (showHelp) Mark.Close else Mark.Expand, 16.dp, palette.onSurfaceVariant)
                            }
                            if (showHelp) {
                                Note(when {
                                    !draft.movement -> "이미 목표가를 만족하면 첫 체결에 감지할 수 있어요. 유지 시간을 설정하면 체결로 확인한 시간만 세요."
                                    draft.advanced.anchor == "open_gap" -> "전일 종가(수정 전)와 당일 시가를 비교해요. 개장 후 5초 내 첫 유효 체결과 시가가 필요해요. 당일 시가는 정정될 수 있어요."
                                    draft.advanced.anchor == "activation" -> "켜진 뒤 정규장에 관측한 최저가나 최고가를 기준으로 해요."
                                    else -> "1~390분 중 감시를 시작한 뒤의 체결만 비교해요. 첫 체결은 기준을 잡고 다음 체결부터는 설정한 시간이 다 지나기 전에도 감지할 수 있어요."
                                }, Modifier.padding(top = 12.dp))
                                if (draft.movement && draft.advanced.anchor != "open_gap") Note(
                                    "다시 켜거나 수정할 때, 새 정규장이 시작되거나 서버 재시작·시세 재연결 뒤에는 기준을 새로 잡아요.",
                                    Modifier.padding(top = 7.dp))
                            }
                        }
                    }
                    Spacer(Modifier.height(19.dp))
                    AdvancedEditor(draft, state.submitted, onDraft, state.soundName, onSound, onSimulation)
                    if (existing?.stageGroup != null)
                        Note("두 단계로 만든 알람이에요. 수정과 삭제는 이 알람에만 적용돼요.", Modifier.padding(top = 12.dp))
                    if (existing != null) {
                        if (existing.lastError.isNotBlank()) Note(existing.lastError, Modifier.padding(top = 14.dp), error = true)
                        if (existing.lastSyncAt > 0) Note("마지막 서버 확인 ${time(existing.lastSyncAt)}", Modifier.padding(top = 7.dp))
                    }
                    if (compact) action()
                }
                if (!compact) action()
            }
        }
    }
    if (confirmDelete && existing != null) {
        AlertDialog(onDismissRequest = { confirmDelete = false }, title = { Text("${existing.symbol} 알람을 삭제할까요?") },
            text = { Text("${existing.description()}\n\n이 기기에서는 즉시 꺼져요. 서버에는 연결될 때 반영돼요.",
                Modifier.verticalScroll(rememberScrollState())) },
            confirmButton = {
                TextButton(onClick = { confirmDelete = false; onDelete() }, modifier = Modifier.testTag("delete_confirm")) {
                    Text("삭제", color = palette.error)
                }
            },
            dismissButton = {
                TextButton(onClick = { confirmDelete = false }, modifier = Modifier.testTag("delete_cancel")) { Text("취소") }
            })
    }
}

@Composable private fun FieldHeading(label: String, top: Int = 27) {
    Text(label, style = fonts.titleMedium, modifier = Modifier.padding(top = top.dp, bottom = 11.dp).semantics { heading() })
}

@Composable private fun FieldError(message: String) {
    Note(message, Modifier.padding(top = 6.dp, start = 3.dp).semantics { error(message) }, error = true)
}

@Composable internal fun SoundRow(soundName: String, onClick: () -> Unit) {
    Surface(onClick = onClick, shape = fieldShape, modifier = Modifier.fillMaxWidth().testTag("sound_open")) {
        Row(Modifier.padding(horizontal = 16.dp, vertical = 17.dp), verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            Glyph(Mark.Speaker, 21.dp, palette.primary)
            Text(soundName, style = fonts.bodyLarge, fontWeight = FontWeight.Medium, modifier = Modifier.weight(1f),
                maxLines = 2, overflow = TextOverflow.Ellipsis)
            Text("최대 음량", style = fonts.bodySmall, color = palette.onSurfaceVariant)
            Glyph(Mark.Next, 17.dp, palette.onSurfaceVariant)
        }
    }
}

@Composable private fun inputColors() = OutlinedTextFieldDefaults.colors(
    focusedContainerColor = palette.surface, unfocusedContainerColor = palette.surface,
    errorContainerColor = palette.surface, unfocusedBorderColor = palette.outlineVariant
)

@Composable
private fun NumericField(
    label: String, value: String, unit: String, tag: String, message: String?, requester: FocusRequester,
    number: Boolean = false, next: (() -> Unit)? = null, change: (String) -> Unit
) {
    val focus = LocalFocusManager.current
    Column {
        Text(label, style = fonts.bodyMedium, color = palette.onSurfaceVariant, modifier = Modifier.padding(start = 3.dp, bottom = 7.dp))
        OutlinedTextField(value, change, singleLine = true, shape = fieldShape, colors = inputColors(),
            keyboardOptions = KeyboardOptions(keyboardType = if (number) KeyboardType.Number else KeyboardType.Decimal,
                imeAction = if (next != null) ImeAction.Next else ImeAction.Done),
            keyboardActions = KeyboardActions(onDone = { focus.clearFocus() }, onNext = { next?.invoke() }),
            textStyle = fonts.titleLarge.copy(fontSize = if (value.length > 12) 18.sp else 23.sp),
            isError = message != null, placeholder = { Text(if (number) "1~390" else "0", style = fonts.bodyLarge) },
            suffix = { Text(unit, style = fonts.bodyLarge, color = palette.onSurfaceVariant) },
            modifier = Modifier.fillMaxWidth().testTag(tag).focusRequester(requester).semantics { contentDescription = "$label $unit" })
        if (message != null) FieldError(message)
    }
}

private class RowFocus {
    val amount = FocusRequester()
    val period = FocusRequester()
    val percent = FocusRequester()
}

@Composable
private fun ConditionFields(
    draft: AlarmDraft, errors: DraftErrors, grouped: Boolean, prefix: String, inputs: RowFocus, stack: Boolean,
    onDraft: (AlarmDraft) -> Unit
) {
    val focus = LocalFocusManager.current
    val amountFocus = inputs.amount
    val periodFocus = inputs.period
    val percentFocus = inputs.percent
    ChoiceGroup(listOf("target" to "목표가", "rise" to "급등", "fall" to "급락"),
        draft.mode, prefix + "mode") {
        focus.clearFocus()
        onDraft(draft.copy(mode = it, advanced = draft.advanced.copy(staged = it != "target" && draft.advanced.staged,
            anchor = if (it == "target") "rolling" else draft.advanced.anchor, hold = if (it == "target") draft.advanced.hold else "")))
    }
    Spacer(Modifier.height(17.dp))
    if (draft.movement) {
        if (!grouped) {
            ChoiceGroup(listOf("rolling" to "최근 N분", "activation" to "켜진 뒤", "open_gap" to "개장 갭"),
                draft.advanced.anchor, "anchor") { anchor ->
                focus.clearFocus()
                onDraft(draft.copy(advanced = draft.advanced.copy(anchor = anchor,
                    volume = if (anchor == "open_gap") "" else draft.advanced.volume)))
            }
            Spacer(Modifier.height(14.dp))
        }
        val period: @Composable () -> Unit = {
            NumericField("최근", draft.minutes, "분", prefix + "window_minutes_input", errors.minutes, periodFocus,
                number = true, next = { percentFocus.requestFocus() }) { onDraft(draft.copy(minutes = it)) }
        }
        val percent: @Composable () -> Unit = {
            NumericField(if (draft.mode == "rise") "상승률" else "하락률", draft.percent, "%",
                prefix + "change_percent_input", errors.percent, percentFocus) {
                onDraft(draft.copy(percent = it))
            }
        }
        // Keep the field in the same composition while the user types a long or invalid number.
        if (!draft.rolling) percent()
        else if (stack) {
            period()
            Spacer(Modifier.height(14.dp))
            percent()
        } else Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Box(Modifier.weight(0.43f)) { period() }
            Box(Modifier.weight(0.57f)) { percent() }
        }
    } else {
        NumericField("목표 가격", draft.price, "USD", prefix + "price_input", errors.price, amountFocus) {
            onDraft(draft.copy(price = it))
        }
        Spacer(Modifier.height(12.dp))
        ChoiceGroup(listOf("lte" to "이하", "gte" to "이상"), draft.targetDirection, prefix + "direction") {
            onDraft(draft.copy(targetDirection = it))
        }
    }
}

@Composable internal fun ChoiceGroup(options: List<Pair<String, String>>, selected: String, tag: String, set: (String) -> Unit) {
    Row(Modifier.fillMaxWidth().clip(fieldShape).background(palette.surfaceVariant).padding(4.dp).selectableGroup()) {
        options.forEach { (key, label) ->
            val chosen = key == selected
            val shape = androidx.compose.foundation.shape.RoundedCornerShape(14.dp)
            Box(Modifier.weight(1f).heightIn(min = 48.dp).clip(shape)
                .background(if (chosen) palette.surface else Color.Transparent)
                .selectable(selected = chosen, onClick = { set(key) }, role = Role.RadioButton)
                .testTag("${tag}_$key").padding(horizontal = 4.dp, vertical = 9.dp), contentAlignment = Alignment.Center) {
                Text(label, style = fonts.labelLarge, fontWeight = if (chosen) FontWeight.Bold else FontWeight.Medium,
                    color = if (chosen) palette.primary else palette.onSurfaceVariant, textAlign = TextAlign.Center)
            }
        }
    }
}
