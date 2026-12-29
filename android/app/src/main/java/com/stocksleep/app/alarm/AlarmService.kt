package com.stocksleep.app.alarm

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaPlayer
import android.media.RingtoneManager
import android.net.Uri
import android.os.*
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.data.AlarmRepository
import com.stocksleep.app.core.PlaybackVolumeOwner

/** One mediaPlayback FGS and one looping player serve every currently undismissed event. */
class AlarmService: Service() {
    private val handler = Handler(Looper.getMainLooper())
    private lateinit var repository: AlarmRepository
    private lateinit var audio: AudioManager
    private lateinit var volume: MaximumAlarmVolume
    private var player: MediaPlayer? = null
    private var vibrator: Vibrator? = null
    private var focus: AudioFocusRequest? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var playingEventId: String = ""
    private var transientLoss = false
    override fun onCreate() {
        super.onCreate(); repository = (application as StockSleepApp).repository
        volume = (application as StockSleepApp).maximumAlarmVolume
        audio = getSystemService(AudioManager::class.java); instance = this
        vibrator = if (Build.VERSION.SDK_INT >= 31) getSystemService(VibratorManager::class.java).defaultVibrator else getSystemService(Vibrator::class.java)
    }
    override fun onBind(intent: Intent?) = null
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (repository.ringing.value.isEmpty()) { stopSelf(); return START_NOT_STICKY }
        try {
            if (Build.VERSION.SDK_INT >= 29) startForeground(AlarmNotifications.ID, AlarmNotifications.build(this), ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
            else startForeground(AlarmNotifications.ID, AlarmNotifications.build(this))
            repository.observe("foreground_service_started", detail = "mediaPlayback")
            repository.playbackRequested(); refresh(retryFailed = true)
        } catch (_: Exception) { repository.playbackFailed("알람 서비스 또는 재생 준비 실패 · 알림에서 다시 열어 주세요"); AlarmNotifications.show(this, fallback = true); stopSelf() }
        return START_STICKY // Recovery reads current durable state; no cached Intent can restore dismissal.
    }
    private fun refresh(retryFailed: Boolean = false) {
        val events = repository.ringing.value
        if (events.isEmpty()) { cleanupAudio(); stopForeground(STOP_FOREGROUND_REMOVE); stopSelf(); return }
        val first = events.first()
        AlarmNotifications.show(this, fallback = player == null && !retryFailed)
        if (playingEventId == first.eventId && player != null) return
        if (!retryFailed && playingEventId == first.eventId && player == null) return
        // Acquire ALARM before dropping PREVIEW or replacing a player: keep the one saved baseline.
        try { volume.acquire(PlaybackVolumeOwner.ALARM) }
        catch (_: Exception) { cleanupAudio(); repository.playbackFailed("이전 음량 저장 실패 · 최대 음량 재생을 준비하지 못했어요"); AlarmNotifications.show(this, fallback = true); return }
        AlarmController.stopPreview()
        cleanupAudio(releaseVolume = false); playingEventId = first.eventId
        val attributes = AlarmController.alarmAudioAttributes()
        focus = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE).setAudioAttributes(attributes)
            .setAcceptsDelayedFocusGain(false).setOnAudioFocusChangeListener({ change ->
                when (change) {
                    AudioManager.AUDIOFOCUS_LOSS -> { cleanupAudio(); repository.playbackFailed("오디오 포커스 상실 · 알림을 열어 재생 필요"); AlarmNotifications.show(this, fallback = true) }
                    AudioManager.AUDIOFOCUS_LOSS_TRANSIENT -> { transientLoss = true; try { player?.pause() } catch (_: Exception) { }; vibrator?.cancel() }
                    AudioManager.AUDIOFOCUS_GAIN -> if (transientLoss && repository.ringing.value.isNotEmpty()) { transientLoss = false; player?.start(); vibrate() }
                }
            }, handler).build()
        if (audio.requestAudioFocus(focus!!) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            repository.playbackFailed("알람 오디오 포커스 획득 실패 · 음량과 시스템 상태를 확인해 주세요")
            cleanupAudio(); AlarmNotifications.show(this, fallback = true); return
        }
        try {
            val selected = repository.soundFor(first)
            var sourceKind = if (selected.isBlank()) "default" else "custom"
            val sound = if (selected.isBlank()) RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM) else Uri.parse(selected)
            val media = MediaPlayer(); player = media
            media.setAudioAttributes(attributes); media.setWakeMode(applicationContext, PowerManager.PARTIAL_WAKE_LOCK)
            try { media.setDataSource(this, sound) }
            catch (_: Exception) { media.reset(); media.setAudioAttributes(attributes); media.setDataSource(this, RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM)); sourceKind = "default_fallback"; repository.diagnostic("선택한 소리를 열지 못해 시스템 기본 알람음 사용") }
            media.isLooping = true
            media.setOnErrorListener { _, _, _ -> cleanupAudio(); repository.playbackFailed("알람 오디오 재생 오류 · 알림에서 다시 열어 주세요"); AlarmNotifications.show(this, fallback = true); true }
            media.prepare(); media.start()
            observePlaybackEnvironment(media, sourceKind, "start")
            handler.postDelayed({ if (player === media && repository.ringing.value.isNotEmpty()) observePlaybackEnvironment(media, sourceKind, "after_1s") }, 1_000)
            wakeLock = getSystemService(PowerManager::class.java).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "StockSleep:AlarmPlayback").apply { acquire() }
            vibrate(); repository.audioStarted()
        } catch (_: Exception) { cleanupAudio(); repository.playbackFailed("시스템 알람음 재생 실패 · 소리 설정을 확인해 주세요"); AlarmNotifications.show(this, fallback = true) }
    }
    private fun observePlaybackEnvironment(media: MediaPlayer, sourceKind: String, phase: String) {
        try {
            val route = media.routedDevice
            val details = "phase=$phase usage=alarm source=$sourceKind ringer_mode=${audio.ringerMode}" +
                " alarm_level=${audio.getStreamVolume(AudioManager.STREAM_ALARM)} alarm_max=${audio.getStreamMaxVolume(AudioManager.STREAM_ALARM)}" +
                " volume_policy=maximum requested_max=${audio.getStreamMaxVolume(AudioManager.STREAM_ALARM)}" +
                " maximum_reached=${audio.getStreamVolume(AudioManager.STREAM_ALARM) == audio.getStreamMaxVolume(AudioManager.STREAM_ALARM) && !audio.isStreamMute(AudioManager.STREAM_ALARM)}" +
                " alarm_muted=${audio.isStreamMute(AudioManager.STREAM_ALARM)} player_playing=${media.isPlaying}" +
                " duration_ms=${media.duration} position_ms=${media.currentPosition}" +
                " route_type=${route?.type ?: -1} route_id=${route?.id ?: -1}"
            repository.observe("audio_environment_observed", detail = details)
        } catch (_: Exception) { repository.observe("audio_environment_unavailable", detail = "phase=$phase") }
    }
    private fun vibrate() { vibrator?.vibrate(VibrationEffect.createWaveform(longArrayOf(0, 650, 350), 0), AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_ALARM).build()) }
    private fun cleanupAudio(releaseVolume: Boolean = true) {
        val oldPlayer = player; player = null
        oldPlayer?.let { try { it.stop() } catch (_: Exception) { }; try { it.release() } catch (_: Exception) { } }
        try { vibrator?.cancel() } catch (_: Exception) { }
        val oldWakeLock = wakeLock; wakeLock = null
        try { if (oldWakeLock?.isHeld == true) oldWakeLock.release() } catch (_: Exception) { }
        val oldFocus = focus; focus = null; transientLoss = false
        try { oldFocus?.let { audio.abandonAudioFocusRequest(it) } } catch (_: Exception) { }
        if (releaseVolume) volume.release(PlaybackVolumeOwner.ALARM)
    }
    override fun onDestroy() { cleanupAudio(); if (instance === this) instance = null; super.onDestroy() }
    companion object {
        @Volatile private var instance: AlarmService? = null
        fun isAudioPlaying(): Boolean = try { instance?.player?.isPlaying == true } catch (_: Exception) { false }
        fun refreshRunning(context: Context) {
            val app = context.applicationContext as StockSleepApp
            Handler(Looper.getMainLooper()).post {
                val service = instance
                if (service != null) service.refresh()
                else if (app.repository.ringing.value.isEmpty()) app.maximumAlarmVolume.release(PlaybackVolumeOwner.ALARM)
                if (app.repository.ringing.value.isEmpty()) AlarmNotifications.cancel(context)
            }
        }
        fun stopAudioImmediately() { instance?.let { service -> if (Looper.myLooper() == Looper.getMainLooper()) service.cleanupAudio() else service.handler.postAtFrontOfQueue { service.cleanupAudio() } } }
    }
}
