package com.stocksleep.app.alarm

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.stocksleep.app.StockSleepApp

class StopAlarmReceiver: BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) { AlarmController.stopAll(context) }
}
class LocalTestReceiver: BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val repo = (context.applicationContext as StockSleepApp).repository
        if (repo.receiveLocalTest(intent.getStringExtra("scheduled_id").orEmpty())) {
            AlarmNotifications.show(context); AlarmController.start(context)
        }
    }
}
class BootReceiver: BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED && intent.action != Intent.ACTION_MY_PACKAGE_REPLACED) return
        val app = context.applicationContext as StockSleepApp
        app.repository.cancelTest()
        if (app.repository.ringing.value.isNotEmpty()) {
            // target 35+ forbids mediaPlayback FGS launch from BOOT_COMPLETED. A visible activity may resume it.
            app.repository.diagnostic("재시작 후 미해제 이벤트 보존 · 알림을 열어 재생 복구 필요")
            AlarmNotifications.show(context, fallback = true)
        }
        app.sync.syncNow()
    }
}
