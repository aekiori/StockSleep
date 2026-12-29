package com.stocksleep.app.ui

import com.stocksleep.app.core.*
import org.junit.Assert.*
import org.junit.Test
import java.io.*

class AlarmDraftTest {
    private val apple = Instrument("AAPL", "Apple", "NAS")
    private val draft = AlarmDraft(symbol = "AAPL", price = "123.45")

    @Test fun newDraftStartsEmptyWithNoOldSelectionOrValidation() {
        val empty = AlarmDraft()
        assertNull(empty.id)
        assertFalse(empty.validated)
        assertTrue(empty.sound.isEmpty() && empty.symbol.isEmpty() && empty.price.isEmpty() && empty.percent.isEmpty())
        assertEquals("target", empty.mode)
        assertEquals("lte", empty.targetDirection)
        assertTrue(empty.errors(false).valid)
        assertNotNull(empty.errors(true).price)
        assertNotNull(empty.errors(true).symbol)
    }

    @Test fun searchMayUseNameButSavingDirectlyNeedsTicker() {
        val typed = draft.picked(apple).typed("애플")
        assertFalse(typed.validated)
        assertTrue(typed.selectedName.isEmpty())
        assertNotNull(typed.errors(true).symbol)
        val selected = typed.picked(apple)
        assertTrue(selected.validated)
        assertTrue(selected.errors(true).valid)
        assertTrue(selected.selectedName.contains("NAS"))
        assertFalse(selected.typed("aapl").validated)
        assertTrue(selected.typed("brk.b").errors(true).valid)
    }

    @Test fun delayedSearchResponseCannotReplaceTypingReselectionOrNewerSameQuery() {
        val first = SearchRequest("AAPL")
        val old = SearchState(pending = first)
        assertSame(old, old.complete(first, "AA", listOf(apple)))
        val cleared = SearchState()
        assertSame(cleared, cleared.complete(first, "AAPL", listOf(apple)))
        val latest = SearchRequest("AAPL")
        val retry = SearchState(pending = latest)
        assertSame(retry, retry.complete(first, "AAPL", listOf(apple)))
        val answer = retry.complete(latest, "AAPL", listOf(apple))
        assertEquals(listOf(apple), answer.results)
        assertNull(answer.pending)
        assertSame(answer, answer.complete(first, "AAPL", null))
    }

    @Test fun searchFailureEmptyAndBoundedResponsesDoNotValidateDirectInput() {
        val ticket = SearchRequest("A")
        fun finish(results: List<Instrument>?) = SearchState(pending = ticket).complete(ticket, "A", results)
        assertTrue(finish(null).note.contains("직접"))
        assertTrue(finish(emptyList()).note.contains("없어요"))
        assertEquals(8, finish(List(30) { apple }).results.size)
        assertFalse(draft.validated)
        assertTrue(draft.errors(true).valid)
    }

    @Test fun modeChangesDoNotLeakFieldsAcrossWireShapes() {
        val target = draft.copy(minutes = "-1", percent = "0", targetDirection = "gte")
        assertTrue(target.errors(true).valid)
        assertEquals(AlarmCondition("gte", "123.45", null, null), target.condition())
        assertTrue(target.summary().contains("$123.45 이상"))
        val change = draft.copy(price = "bad", mode = "rise", minutes = "390", percent = "2.50")
        assertTrue(change.errors(true).valid)
        assertEquals(AlarmCondition("rise", null, 390, "2.50"), change.condition())
        assertEquals("최근 390분 최저가보다 2.50% 이상 오르면 울려요.", change.summary())
        assertEquals("최근 390분 최고가보다 2.50% 이상 내리면 울려요.", change.copy(mode = "fall").summary())
    }

    @Test fun invalidOrBlankMovementShowsInlineErrorsOnlyForRelevantInputs() {
        val change = draft.copy(mode = "fall", minutes = "", percent = "", price = "-1")
        assertTrue(change.errors(false).valid)
        assertNotNull(change.errors(true).percent)
        assertNotNull(change.errors(true).minutes)
        assertNull(change.errors(true).price)
        listOf("0", "391", "01", "1.0", "-1", "1 ").forEach {
            assertNotNull(change.copy(minutes = it).errors(false).minutes)
        }
        listOf("0", "-1", "100", "100.01", "1e-4", "0.0000000000001", "01", ".5").forEach {
            val wrong = change.copy(minutes = "5", percent = it)
            assertNotNull(wrong.errors(false).percent)
            assertFalse(wrong.summary().contains("$it%"))
            assertTrue(runCatching { wrong.condition() }.isFailure)
        }
    }

    @Test fun decimalBoundsRetainEveryDigitWithoutDoubleRounding() {
        val huge = "999999999999.999999999999"
        assertTrue(draft.copy(price = huge).summary().contains(huge))
        assertEquals(huge, draft.copy(mode = "rise", percent = huge).condition().changePercent)
        assertTrue(draft.copy(mode = "fall", percent = "99.999999999999").errors(true).valid)
        assertTrue(draft.copy(mode = "rise", minutes = "1", percent = "0.000000000001").errors(true).valid)
        listOf("0", "00.1", "13.", "1e2", "1000000000000", "1.1234567890123", "NaN").forEach {
            assertNotNull(draft.copy(price = it).errors(false).price)
            assertTrue(runCatching { draft.copy(price = it).condition() }.isFailure)
        }
    }

    @Test fun editingAnOffRulePreservesOffAndSoundUsingProductionReducer() {
        val row = AlarmRule("old", "AAPL", "20", "gte", "content://fixture/alarm",
            enabled = false, version = 10, activationId = "before", instrumentValidated = true)
        val edit = AlarmDraft.edit(row).copy(mode = "fall", minutes = "3", percent = "0.3")
        val condition = edit.condition()
        val (_, updated) = AlarmStateMachine.save(AlarmState(rules = listOf(row)), edit.id, edit.symbol,
            condition.targetPrice, condition.direction, edit.sound, edit.validated, condition.windowMinutes,
            condition.changePercent) { "after" }
        assertFalse(updated.enabled)
        assertEquals(row.id, updated.id)
        assertEquals(row.soundUri, updated.soundUri)
        assertTrue(updated.instrumentValidated)
        assertEquals("pending", updated.syncState)
        assertEquals(11L, updated.version)
        assertEquals("after", updated.activationId)
        assertEquals(condition, AlarmDraft.edit(updated).condition())
    }

    @Test fun navigationAndNonSecretEditorDraftSurviveRecreation() {
        assertEquals(Page.Home, Page.Editor.parent())
        assertEquals(Page.Editor, Page.Sound.parent())
        assertEquals(Page.Home, Page.Settings.parent())
        assertEquals(Page.DeviceTest, Page.TestSound.parent())
        listOf(Page.Server, Page.Permissions, Page.DeviceTest).forEach { assertEquals(Page.Settings, it.parent()) }
        val input = draft.copy(mode = "rise", minutes = "3", percent = "4.1").picked(apple)
        val saved = ByteArrayOutputStream()
        ObjectOutputStream(saved).use { it.writeObject(input) }
        assertEquals(input, ObjectInputStream(ByteArrayInputStream(saved.toByteArray())).use { it.readObject() })
    }
}
