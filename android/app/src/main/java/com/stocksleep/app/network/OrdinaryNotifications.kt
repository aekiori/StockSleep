package com.stocksleep.app.network

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import com.stocksleep.app.MainActivity
import com.stocksleep.app.R
import com.stocksleep.app.core.AlarmEvent
import com.stocksleep.app.core.alertDetails
import com.stocksleep.app.core.alertTitle

/** Independent of the alarm channel, full-screen activities, volume lease and playback service. */
internal object OrdinaryNotifications {
    fun price(context: Context, event: AlarmEvent): Boolean {
        require(event.options?.action == "notify")
        return post(context, "stock_moves_v1", "주가 일반 알림", event.eventId, event.alertTitle(), event.alertDetails())
    }
    fun loss(context: Context, id: String, detail: String) =
        post(context, "night_health_v1", "취침 중 연결 장애", id, "StockSleep · 감시 연결 확인", detail)

    private fun post(context: Context, channel: String, name: String, tag: String, title: String, detail: String): Boolean {
        val manager = context.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel(channel, name, NotificationManager.IMPORTANCE_DEFAULT))
        if (!manager.areNotificationsEnabled() || manager.getNotificationChannel(channel)?.importance == NotificationManager.IMPORTANCE_NONE) return false
        val open = PendingIntent.getActivity(context, 51, Intent(context, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP), PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val notification = NotificationCompat.Builder(context, channel).setSmallIcon(R.drawable.ic_alarm)
            .setContentTitle(title).setContentText(detail).setAutoCancel(true).setContentIntent(open)
            .setStyle(NotificationCompat.BigTextStyle().bigText(detail)).setCategory(NotificationCompat.CATEGORY_STATUS).build()
        return try { manager.notify(tag, 4102, notification); true } catch (_: SecurityException) { false }
    }
}
