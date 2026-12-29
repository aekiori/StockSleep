package com.stocksleep.app.network

import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.alarm.AlarmController
import com.stocksleep.app.alarm.AlarmNotifications
import com.stocksleep.app.alarm.AlarmService
import com.stocksleep.app.core.EventParser
import com.stocksleep.app.core.AlarmStateMachine

class StockMessagingService: FirebaseMessagingService() {
    override fun onNewToken(token: String) {
        val app = application as StockSleepApp
        try { app.repository.acceptToken(token) } catch (_: Exception) { }
    }
    override fun onMessageReceived(message: RemoteMessage) {
        val app = application as StockSleepApp
        try {
            if (message.data["kind"] == "watchdog") { app.night.heartbeat(message.data); return }
            val event = EventParser.parse(message.data)
            app.repository.accept(event)
            if (event.options?.action != null) {
                // Exact redeliveries may finish a pending or blocked post, never a confirmed one.
                if (event.options.action == "notify") app.repository.postNotice(event) { OrdinaryNotifications.price(this, it) }
                app.sync.changes()
                return
            }
            // A durable acceptance followed by process death before playback must recover on a high-priority retry.
            // Only the exact, still-undismissed payload/current activation qualifies; it never creates a second event/player.
            if (!AlarmStateMachine.canResumeKnownEvent(app.repository.snapshot.value, event)) { app.sync.changes(); return }
            // User-visible notification is local and precedes all asynchronous network ACK work.
            val fallback = message.priority != RemoteMessage.PRIORITY_HIGH && !AlarmService.isAudioPlaying()
            AlarmNotifications.show(this, fallback = fallback)
            if (message.priority == RemoteMessage.PRIORITY_HIGH) AlarmController.start(this)
            else if (fallback) app.repository.playbackFailed("일반 우선순위 수신 · 알림을 열어 알람 재생 필요")
            app.sync.changes()
        } catch (_: Exception) {
            try { app.repository.diagnostic("원격 이벤트 형식 또는 로컬 저장 오류 · 재생하지 않음") } catch (_: Exception) { }
        }
    }
}
