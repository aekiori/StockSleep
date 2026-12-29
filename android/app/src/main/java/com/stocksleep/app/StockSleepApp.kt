package com.stocksleep.app

import android.app.Application
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import com.stocksleep.app.alarm.AlarmNotifications
import com.stocksleep.app.alarm.AlarmService
import com.stocksleep.app.alarm.MaximumAlarmVolume
import com.stocksleep.app.data.AlarmRepository
import com.stocksleep.app.network.SyncCoordinator
import com.stocksleep.app.network.NightManager

class StockSleepApp: Application() {
    lateinit var repository: AlarmRepository; private set
    lateinit var maximumAlarmVolume: MaximumAlarmVolume; private set
    lateinit var sync: SyncCoordinator; private set
    internal lateinit var night: NightManager; private set
    override fun onCreate() {
        super.onCreate()
        repository = AlarmRepository(this)
        maximumAlarmVolume = MaximumAlarmVolume(this, repository)
        sync = SyncCoordinator(this, repository)
        night = NightManager(this, repository, sync)
        repository.onPairingChanged = { night.reset() }
        AlarmNotifications.createChannel(this)
        repository.onMutation = { sync.changes(); night.refreshWatch() }
        repository.onRingingChanged = { AlarmService.refreshRunning(this) }
        night.refreshWatch(restore = true)
        sync.schedulePeriodic()
        refreshFcmToken()
    }
    fun refreshFcmToken() {
        if (!BuildConfig.FCM_CONFIGURED || FirebaseApp.getApps(this).isEmpty()) return
        val ticket = repository.tokenRequest()
        FirebaseMessaging.getInstance().token.addOnSuccessListener { token ->
            try { repository.acceptToken(token, ticket) } catch (_: Exception) { }
        }
    }
}
