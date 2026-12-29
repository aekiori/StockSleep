package com.stocksleep.app.alarm

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.core.app.NotificationCompat
import com.stocksleep.app.R
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.core.alertDetails
import com.stocksleep.app.core.alertTitle

object AlarmNotifications {
    const val CHANNEL = "price_alarms_v1"
    const val ID = 4101
    fun createChannel(context: Context) {
        context.getSystemService(NotificationManager::class.java).createNotificationChannel(
            NotificationChannel(CHANNEL, "반복 가격 알람", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "소리와 진동은 알람 재생 서비스가 반복합니다. 알림에서 즉시 끌 수 있습니다."
                setSound(null, null); enableVibration(false); lockscreenVisibility = Notification.VISIBILITY_PUBLIC
            })
    }
    fun build(context: Context, fallback: Boolean = false): Notification {
        val repo = (context.applicationContext as StockSleepApp).repository
        val events = repo.ringing.value
        val first = events.firstOrNull()
        val title = if (events.size > 1) "StockSleep · 알람 ${events.size}건" else first?.alertTitle() ?: "StockSleep 알람"
        val action = if (fallback) "알림을 열어 알람 재생 · 끄기는 즉시 로컬 처리" else "직접 끌 때까지 소리·진동 반복"
        val details = events.joinToString("\n") {
            (if (events.size > 1) "${it.alertTitle()} · " else "") + it.alertDetails()
        }
        val text = if (fallback || first == null) action else details
        val open = PendingIntent.getActivity(context, 41, Intent(context, RingingActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP), PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val stop = PendingIntent.getBroadcast(context, 42, Intent(context, StopAlarmReceiver::class.java), PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val manager = context.getSystemService(NotificationManager::class.java)
        return NotificationCompat.Builder(context, CHANNEL).setSmallIcon(R.drawable.ic_alarm).setContentTitle(title).setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText("$details\n$action")).setPriority(NotificationCompat.PRIORITY_MAX)
            .setCategory(NotificationCompat.CATEGORY_ALARM).setOngoing(true).setAutoCancel(false).setOnlyAlertOnce(true)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC).setContentIntent(open)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .addAction(R.drawable.ic_alarm, if (events.size > 1) "울리는 알람 모두 끄기" else "알람 끄기", stop)
            .apply { if (Build.VERSION.SDK_INT < 34 || manager.canUseFullScreenIntent()) setFullScreenIntent(open, true) }
            .build()
    }
    fun show(context: Context, fallback: Boolean = false) {
        val repo = (context.applicationContext as StockSleepApp).repository
        val manager = context.getSystemService(NotificationManager::class.java)
        if (repo.ringing.value.isEmpty()) { cancel(context); return }
        try { manager.notify(ID, build(context, fallback)); repo.observe(if (manager.areNotificationsEnabled()) "notification_post_api_succeeded" else "notification_permission_blocked", detail = "does_not_prove_screen_presentation") }
        catch (_: SecurityException) { (context.applicationContext as StockSleepApp).repository.diagnostic("알림 권한이 없어 알림 표시 실패") }
    }
    fun cancel(context: Context) { context.getSystemService(NotificationManager::class.java).cancel(ID) }
}
