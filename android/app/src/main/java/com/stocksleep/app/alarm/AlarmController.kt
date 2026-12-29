package com.stocksleep.app.alarm

import android.Manifest
import android.app.AlarmManager
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.media.MediaPlayer
import android.media.RingtoneManager
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.core.content.ContextCompat
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.core.PlaybackVolumeOwner
import java.util.UUID

object AlarmController {
    private var preview: MediaPlayer? = null
    private var previewVolume: MaximumAlarmVolume? = null
    private val previewHandler = Handler(Looper.getMainLooper())
    fun start(context: Context) {
        val app = context.applicationContext as StockSleepApp
        if (app.repository.ringing.value.isEmpty()) return
        try { ContextCompat.startForegroundService(context, Intent(context, AlarmService::class.java)) }
        catch (_: Exception) {
            app.repository.playbackFailed("백그라운드 알람 서비스 시작 실패 · 알림을 열어 재생 필요")
            AlarmNotifications.show(context, fallback = true)
        }
    }
    fun stopAll(context: Context) {
        val app = context.applicationContext as StockSleepApp
        // No network call is awaited. Even a persistence error cannot keep the current speaker ringing.
        try { app.repository.dismissAll() } finally {
            runCatching { cancelDeviceTest(context, persist = false) }
            AlarmService.stopAudioImmediately()
            context.stopService(Intent(context, AlarmService::class.java))
            stopPreview(); AlarmNotifications.cancel(context)
            app.maximumAlarmVolume.release(PlaybackVolumeOwner.ALARM)
            app.sync.changes()
        }
    }
    fun previewSound(context: Context, uri: String) {
        val app = context.applicationContext as StockSleepApp
        check(app.repository.ringing.value.isEmpty()) { "울리는 알람을 먼저 꺼 주세요." }
        stopPreview()
        val sound = if (uri.isBlank()) RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM) else Uri.parse(uri)
        val player = MediaPlayer()
        try {
            player.setAudioAttributes(alarmAudioAttributes())
            player.setDataSource(context, sound); player.prepare(); player.isLooping = false
            app.maximumAlarmVolume.acquire(PlaybackVolumeOwner.PREVIEW)
            previewVolume = app.maximumAlarmVolume; preview = player
            player.setOnCompletionListener { stopPreview() }
            player.setOnErrorListener { _, _, _ -> stopPreview(); true }
            player.start()
            app.repository.observe("preview_audio_start_api_succeeded", detail = "usage=alarm source=${if (uri.isBlank()) "default" else "custom"} volume_policy=maximum does_not_prove_audibility")
            previewHandler.postDelayed({ stopPreview() }, 8_000) // Only the explicit audition is bounded, never the actual alarm.
        } catch (failure: Exception) {
            if (preview === player) stopPreview() else player.release()
            throw IllegalStateException("선택한 알람음을 재생하지 못했어요.", failure)
        }
    }
    internal fun alarmAudioAttributes(): AudioAttributes = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_ALARM).setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION).build()
    fun stopPreview() {
        previewHandler.removeCallbacksAndMessages(null)
        val player = preview; preview = null
        val volume = previewVolume; previewVolume = null
        try { player?.run { try { stop() } catch (_: Exception) { }; try { release() } catch (_: Exception) { } } }
        finally { volume?.release(PlaybackVolumeOwner.PREVIEW) }
    }
    fun scheduleDeviceTest(context: Context, delaySeconds: Int = 10, soundUri: String = "") {
        require(delaySeconds in 5..120)
        val manager = context.getSystemService(AlarmManager::class.java)
        check(Build.VERSION.SDK_INT < 31 || manager.canScheduleExactAlarms()) { "알람 및 리마인더 접근을 먼저 허용해 주세요." }
        val repo = (context.applicationContext as StockSleepApp).repository
        val id = UUID.randomUUID().toString()
        val due = System.currentTimeMillis() + delaySeconds * 1000L
        repo.scheduleTest(id, due, soundUri)
        try { manager.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, due, testIntent(context, id)) }
        catch (failure: Exception) { repo.cancelTest(); throw failure }
    }
    fun cancelDeviceTest(context: Context, persist: Boolean = true) {
        context.getSystemService(AlarmManager::class.java).cancel(testIntent(context, ""))
        if (persist) (context.applicationContext as StockSleepApp).repository.cancelTest()
    }
    private fun testIntent(context: Context, id: String): PendingIntent = PendingIntent.getBroadcast(context, 101,
        Intent(context, LocalTestReceiver::class.java).putExtra("scheduled_id", id), PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    fun readiness(context: Context): List<String> = buildList {
        val manager = context.getSystemService(NotificationManager::class.java)
        if (!manager.areNotificationsEnabled() || (Build.VERSION.SDK_INT >= 33 && ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)) add("알림 허용 필요")
        if (Build.VERSION.SDK_INT >= 34 && !manager.canUseFullScreenIntent()) add("전체 화면 알림 접근 필요")
        if (Build.VERSION.SDK_INT >= 31 && !context.getSystemService(AlarmManager::class.java).canScheduleExactAlarms()) add("알람 및 리마인더 접근 필요 · 기기 시험과 감시 확인 경보용")
        if (manager.currentInterruptionFilter != NotificationManager.INTERRUPTION_FILTER_ALL) add("방해금지 중 · 시스템에서 알람 허용을 확인해 주세요")
        val channel = manager.getNotificationChannel(AlarmNotifications.CHANNEL)
        if (channel != null && channel.importance < NotificationManager.IMPORTANCE_HIGH) add("반복 가격 알람 채널을 높은 중요도로 허용해 주세요")
    }
}
