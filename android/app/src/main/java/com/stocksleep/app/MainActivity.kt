package com.stocksleep.app

import android.app.Activity
import android.content.Intent
import android.media.AudioManager
import android.media.RingtoneManager
import android.net.Uri
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import com.stocksleep.app.alarm.AlarmController
import com.stocksleep.app.ui.StockSleepRoot

class MainActivity: ComponentActivity() {
    private val selectedSound = mutableStateOf<String?>(null)
    private val resumed = mutableIntStateOf(0)
    private val picker = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == Activity.RESULT_OK) {
            @Suppress("DEPRECATION") val sound = result.data?.getParcelableExtra<Uri>(RingtoneManager.EXTRA_RINGTONE_PICKED_URI)
            if (sound != null) selectedSound.value = if (sound == RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM)) "" else sound.toString()
        }
    }
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState); enableEdgeToEdge(); volumeControlStream = AudioManager.STREAM_ALARM
        setContent { StockSleepRoot(application as StockSleepApp, resumed.intValue, selectedSound.value,
            onSoundConsumed = { selectedSound.value = null }, onPickSound = { existing ->
                picker.launch(Intent(RingtoneManager.ACTION_RINGTONE_PICKER).apply {
                    putExtra(RingtoneManager.EXTRA_RINGTONE_TYPE, RingtoneManager.TYPE_ALARM)
                    putExtra(RingtoneManager.EXTRA_RINGTONE_TITLE, "StockSleep 알람 소리")
                    putExtra(RingtoneManager.EXTRA_RINGTONE_SHOW_DEFAULT, true)
                    putExtra(RingtoneManager.EXTRA_RINGTONE_SHOW_SILENT, false)
                    putExtra(RingtoneManager.EXTRA_RINGTONE_EXISTING_URI, if (existing.isBlank()) RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM) else Uri.parse(existing))
                })
            }) }
    }
    override fun onResume() {
        super.onResume(); resumed.intValue++
        val app = application as StockSleepApp
        app.maximumAlarmVolume.recoverIfIdle()
        app.refreshFcmToken(); app.sync.syncNow()
        if (app.repository.ringing.value.isNotEmpty()) AlarmController.start(this)
    }
    override fun onStop() { AlarmController.stopPreview(); super.onStop() }
}
