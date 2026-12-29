package com.stocksleep.app.core

enum class PlaybackVolumeOwner { ALARM, PREVIEW }
data class AlarmVolumeBaseline(val level: Int, val muted: Boolean)
data class PlaybackVolumeLease(
    val original: AlarmVolumeBaseline? = null,
    val owners: Set<PlaybackVolumeOwner> = emptySet()
)

/** Ownership is separate from the observed volume. A pending restore keeps its original baseline. */
object PlaybackVolumeLeaseMachine {
    fun acquire(state: PlaybackVolumeLease, owner: PlaybackVolumeOwner, observed: AlarmVolumeBaseline): PlaybackVolumeLease =
        state.copy(original = state.original ?: observed, owners = state.owners + owner)

    fun release(state: PlaybackVolumeLease, owner: PlaybackVolumeOwner): PlaybackVolumeLease =
        state.copy(owners = state.owners - owner)

    fun recover(state: PlaybackVolumeLease, hasUndismissedAlarm: Boolean): PlaybackVolumeLease = state.copy(
        owners = if (hasUndismissedAlarm && PlaybackVolumeOwner.ALARM in state.owners) setOf(PlaybackVolumeOwner.ALARM) else emptySet()
    )

    fun restored(state: PlaybackVolumeLease): PlaybackVolumeLease {
        check(state.owners.isEmpty()) { "An active player still owns the volume." }
        return PlaybackVolumeLease()
    }
}
