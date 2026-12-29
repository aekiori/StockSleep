package com.stocksleep.app.core

import org.junit.Assert.*
import org.junit.Test

class PlaybackVolumeLeaseTest {
    private val original = AlarmVolumeBaseline(5, false)
    private val maximum = AlarmVolumeBaseline(15, false)
    private fun alarm() = PlaybackVolumeLeaseMachine.acquire(PlaybackVolumeLease(), PlaybackVolumeOwner.ALARM, original)
    private fun preview() = PlaybackVolumeLeaseMachine.acquire(PlaybackVolumeLease(), PlaybackVolumeOwner.PREVIEW, original)

    @Test fun firstPlaybackCapturesObservedOriginal() {
        val state = preview()
        assertEquals(original, state.original)
        assertEquals(setOf(PlaybackVolumeOwner.PREVIEW), state.owners)
    }
    @Test fun repeatedStartCannotOverwriteOriginalWithMaximum() {
        val state = alarm()
        assertEquals(state, PlaybackVolumeLeaseMachine.acquire(state, PlaybackVolumeOwner.ALARM, maximum))
    }
    @Test fun overlappingOwnersRestoreOnlyAfterLastRelease() {
        val both = PlaybackVolumeLeaseMachine.acquire(preview(), PlaybackVolumeOwner.ALARM, maximum)
        val one = PlaybackVolumeLeaseMachine.release(both, PlaybackVolumeOwner.PREVIEW)
        assertEquals(setOf(PlaybackVolumeOwner.ALARM), one.owners)
        assertEquals(original, one.original)
        val stopped = PlaybackVolumeLeaseMachine.release(one, PlaybackVolumeOwner.ALARM)
        assertTrue(stopped.owners.isEmpty())
        assertEquals(original, stopped.original) // Baseline survives until restoration is confirmed.
        assertEquals(PlaybackVolumeLease(), PlaybackVolumeLeaseMachine.restored(stopped))
    }
    @Test fun previewToAlarmHandoffPreservesMutedOriginal() {
        val baseline = AlarmVolumeBaseline(0, true)
        val audition = PlaybackVolumeLeaseMachine.acquire(PlaybackVolumeLease(), PlaybackVolumeOwner.PREVIEW, baseline)
        val handed = PlaybackVolumeLeaseMachine.release(
            PlaybackVolumeLeaseMachine.acquire(audition, PlaybackVolumeOwner.ALARM, maximum), PlaybackVolumeOwner.PREVIEW)
        assertEquals(baseline, handed.original)
        assertEquals(setOf(PlaybackVolumeOwner.ALARM), handed.owners)
    }
    @Test fun processDeathDuringPreviewLeavesRestorePending() {
        val recovered = PlaybackVolumeLeaseMachine.recover(preview(), hasUndismissedAlarm = false)
        assertTrue(recovered.owners.isEmpty())
        assertEquals(original, recovered.original)
    }
    @Test fun restartOfUndismissedAlarmRetainsBaselineAndDropsDeadPreview() {
        val both = PlaybackVolumeLeaseMachine.acquire(preview(), PlaybackVolumeOwner.ALARM, maximum)
        val recovered = PlaybackVolumeLeaseMachine.recover(both, hasUndismissedAlarm = true)
        assertEquals(setOf(PlaybackVolumeOwner.ALARM), recovered.owners)
        assertEquals(original, PlaybackVolumeLeaseMachine.acquire(recovered, PlaybackVolumeOwner.ALARM, maximum).original)
    }
    @Test fun durableDismissalMakesRecoveredAlarmRestorePending() {
        val recovered = PlaybackVolumeLeaseMachine.recover(alarm(), hasUndismissedAlarm = false)
        assertTrue(recovered.owners.isEmpty())
        assertEquals(original, recovered.original)
    }
    @Test fun failedRestoreAndNextStartPreserveOutstandingOriginal() {
        val pending = PlaybackVolumeLeaseMachine.release(alarm(), PlaybackVolumeOwner.ALARM)
        val restarted = PlaybackVolumeLeaseMachine.acquire(pending, PlaybackVolumeOwner.PREVIEW, maximum)
        assertEquals(original, restarted.original)
    }
    @Test(expected = IllegalStateException::class) fun activeOwnerCannotClearBaseline() {
        PlaybackVolumeLeaseMachine.restored(alarm())
    }
}
