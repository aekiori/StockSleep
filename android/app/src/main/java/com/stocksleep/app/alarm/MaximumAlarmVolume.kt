package com.stocksleep.app.alarm

import android.content.Context
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import android.util.AtomicFile
import com.stocksleep.app.core.*
import com.stocksleep.app.data.AlarmRepository
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

data class MaximumAlarmVolumeStatus(val active: Boolean = false, val issue: String = "")

/** One main-thread owner controls both players. Original volume is fsynced before any override. */
class MaximumAlarmVolume(context: Context, private val repository: AlarmRepository) {
    private val audio = context.getSystemService(AudioManager::class.java)
    private val file = AtomicFile(File(context.filesDir, "alarm-volume-lease.json"))
    private val handler = Handler(Looper.getMainLooper())
    private var lease = PlaybackVolumeLease()
    private var readable = true
    private var enforcing = false
    private var lastFailure = ""
    private val _status = MutableStateFlow(MaximumAlarmVolumeStatus())
    val status = _status.asStateFlow()
    private val checkVolume = object: Runnable {
        override fun run() {
            if (!enforcing || lease.owners.isEmpty()) return
            requestMaximum("monitor")
            handler.postDelayed(this, 250)
        }
    }

    init {
        try {
            lease = read()
            val recovered = PlaybackVolumeLeaseMachine.recover(lease, repository.ringing.value.isNotEmpty())
            if (recovered != lease) persist(recovered)
            lease = recovered
            if (lease.original != null && lease.owners.isEmpty()) restore("process_recovery")
            else if (lease.original != null) observe("alarm_volume_recovery_pending", "undismissed_alarm original_preserved=true")
        } catch (_: Exception) {
            readable = false
            _status.value = MaximumAlarmVolumeStatus(issue = "이전 알람 음량 저장을 확인하지 못했어요.")
            observe("alarm_volume_recovery_failed", "saved_state_preserved=true")
        }
    }

    fun acquire(owner: PlaybackVolumeOwner) {
        check(Looper.myLooper() == Looper.getMainLooper())
        check(readable) { "이전 음량 저장을 읽지 못해 최대 음량을 요청하지 못했어요." }
        val observed = AlarmVolumeBaseline(audio.getStreamVolume(AudioManager.STREAM_ALARM), audio.isStreamMute(AudioManager.STREAM_ALARM))
        val next = PlaybackVolumeLeaseMachine.acquire(lease, owner, observed)
        if (next != lease) {
            try { persist(next) } catch (_: Exception) {
                _status.value = MaximumAlarmVolumeStatus(issue = "이전 음량을 저장하지 못해 최대 음량을 요청하지 못했어요.")
                observe("alarm_volume_acquire_failed", "owner=$owner override_attempted=false")
                throw IllegalStateException("이전 음량을 저장하지 못했어요.")
            }
            lease = next
        }
        requestMaximum("acquire_$owner")
        if (!enforcing) { enforcing = true; handler.postDelayed(checkVolume, 250) }
    }

    fun release(owner: PlaybackVolumeOwner) {
        if (Looper.myLooper() != Looper.getMainLooper()) { handler.post { release(owner) }; return }
        if (!readable) return
        val next = PlaybackVolumeLeaseMachine.release(lease, owner)
        if (next != lease) {
            // A write failure keeps the on-disk baseline. Recovery also checks durable dismissal.
            try { persist(next) } catch (_: Exception) { observe("alarm_volume_release_save_failed", "original_preserved=true") }
            lease = next
        }
        if (lease.owners.isEmpty()) {
            enforcing = false; handler.removeCallbacks(checkVolume)
            restore("release_$owner")
        }
    }

    fun recoverIfIdle() {
        if (readable && !enforcing && lease.owners.isEmpty()) restore("visible_resume")
    }

    private fun requestMaximum(reason: String) {
        try { applyMaximum(reason) } catch (_: Exception) {
            _status.value = MaximumAlarmVolumeStatus(active = true, issue = "최대 알람 음량의 적용 상태를 읽지 못했어요.")
            if (lastFailure != "observation_failed") observe("alarm_volume_observation_failed", "reason=$reason requested_policy=maximum")
            lastFailure = "observation_failed"
        }
    }

    private fun applyMaximum(reason: String) {
        val maximum = audio.getStreamMaxVolume(AudioManager.STREAM_ALARM)
        val before = audio.getStreamVolume(AudioManager.STREAM_ALARM)
        val wasMuted = audio.isStreamMute(AudioManager.STREAM_ALARM)
        var failure = ""
        if (before != maximum || wasMuted) try {
            if (before != maximum) audio.setStreamVolume(AudioManager.STREAM_ALARM, maximum, 0)
            if (audio.isStreamMute(AudioManager.STREAM_ALARM)) audio.adjustStreamVolume(AudioManager.STREAM_ALARM, AudioManager.ADJUST_UNMUTE, 0)
        } catch (_: Exception) { failure = "system_rejected" }
        val actual = audio.getStreamVolume(AudioManager.STREAM_ALARM)
        val muted = audio.isStreamMute(AudioManager.STREAM_ALARM)
        val reached = actual == maximum && !muted
        _status.value = MaximumAlarmVolumeStatus(active = true, issue = if (reached) "" else "최대 음량 요청이 적용되지 않았어요. 시스템 알람·방해금지 설정을 확인해 주세요.")
        val detail = "reason=$reason requested=$maximum before=$before actual=$actual muted=$muted maximum_reached=$reached volume_fixed=${audio.isVolumeFixed} failure=${failure.ifBlank { "none" }} ringer_mode=${audio.ringerMode}"
        if (reason != "monitor" || ((before != maximum || wasMuted) && (reached || detail != lastFailure))) observe("alarm_volume_maximum_requested", detail)
        lastFailure = if (reached) "" else detail
    }

    private fun restore(reason: String) {
        val original = lease.original ?: run { _status.value = MaximumAlarmVolumeStatus(); return }
        try {
            val maximum = audio.getStreamMaxVolume(AudioManager.STREAM_ALARM)
            val target = original.level.coerceIn(0, maximum)
            if (audio.getStreamVolume(AudioManager.STREAM_ALARM) != target) audio.setStreamVolume(AudioManager.STREAM_ALARM, target, 0)
            if (audio.isStreamMute(AudioManager.STREAM_ALARM) != original.muted) audio.adjustStreamVolume(AudioManager.STREAM_ALARM,
                if (original.muted) AudioManager.ADJUST_MUTE else AudioManager.ADJUST_UNMUTE, 0)
            val actual = audio.getStreamVolume(AudioManager.STREAM_ALARM)
            val muted = audio.isStreamMute(AudioManager.STREAM_ALARM)
            check(actual == target && muted == original.muted)
            val cleared = PlaybackVolumeLeaseMachine.restored(lease)
            persist(cleared) // Clear only after the observed restore succeeded.
            lease = cleared; _status.value = MaximumAlarmVolumeStatus(); lastFailure = ""
            observe("alarm_volume_restored", "reason=$reason original=${original.level} actual=$actual muted=$muted ringer_mode=${audio.ringerMode}")
        } catch (_: Exception) {
            _status.value = MaximumAlarmVolumeStatus(issue = "이전 알람 음량 복원이 아직 확인되지 않았어요. 앱을 다시 열면 복원을 다시 확인해요.")
            observe("alarm_volume_restore_pending", "reason=$reason original_preserved=true")
        }
    }

    private fun observe(stage: String, detail: String) { try { repository.observe(stage, detail = detail) } catch (_: Exception) { } }
    private fun read(): PlaybackVolumeLease {
        if (!file.baseFile.exists() && !File(file.baseFile.path + ".bak").exists()) return PlaybackVolumeLease()
        val json = JSONObject(file.openRead().use { it.readBytes().toString(Charsets.UTF_8) })
        require(json.getInt("schema") == 1)
        val original = if (json.isNull("original_level")) null else AlarmVolumeBaseline(json.getInt("original_level"), json.getBoolean("original_muted"))
        require(original == null || original.level >= 0)
        val owners = json.getJSONArray("owners").let { array -> (0 until array.length()).map { PlaybackVolumeOwner.valueOf(array.getString(it)) }.toSet() }
        require(original != null || owners.isEmpty())
        return PlaybackVolumeLease(original, owners)
    }
    private fun persist(state: PlaybackVolumeLease) {
        val json = JSONObject().put("schema", 1).put("original_level", state.original?.level ?: JSONObject.NULL)
            .put("original_muted", state.original?.muted ?: false).put("owners", JSONArray(state.owners.map { it.name }))
        val output = file.startWrite()
        try { output.write(json.toString().toByteArray(Charsets.UTF_8)); file.finishWrite(output) }
        catch (failure: Throwable) { file.failWrite(output); throw failure }
    }
}
