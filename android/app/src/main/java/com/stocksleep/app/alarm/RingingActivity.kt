package com.stocksleep.app.alarm

import android.os.Bundle
import android.media.AudioManager
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.ui.RingingContent
import com.stocksleep.app.ui.StockSleepTheme

class RingingActivity: ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState); enableEdgeToEdge(); setShowWhenLocked(true); setTurnScreenOn(true)
        volumeControlStream = AudioManager.STREAM_ALARM
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val app = application as StockSleepApp
        setContent { StockSleepTheme {
            val events by app.repository.ringing.collectAsStateWithLifecycle()
            LaunchedEffect(events.isEmpty()) { if (events.isEmpty()) finish() }
            RingingContent(app, onStopped = { finish() })
        } }
    }
    override fun onStart() { super.onStart(); AlarmController.start(this) }
}
