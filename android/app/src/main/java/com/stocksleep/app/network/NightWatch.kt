package com.stocksleep.app.network

import android.app.AlarmManager
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.SystemClock
import android.provider.Settings
import com.stocksleep.app.BuildConfig
import com.stocksleep.app.alarm.AlarmController
import com.stocksleep.app.alarm.AlarmNotifications
import com.stocksleep.app.alarm.WatchdogReceiver
import com.stocksleep.app.data.AlarmRepository
import org.json.JSONObject

internal class WatchError(val reason: String) : Exception(reason)

internal data class WatchView(val plan: WatchPlan? = null, val error: String? = null)

/** One outstanding exact alarm, independent of the local sound test and WorkManager.
 * All transitions (including changes to rules and the paired device) use the repository lock.
 */
internal class NightWatch(
    private val context: Context, private val repo: AlarmRepository, private val activeSession: () -> String?
) {
    private val prefs = context.getSharedPreferences("night-watch-v1", Context.MODE_PRIVATE)
    private val manager get() = context.getSystemService(AlarmManager::class.java)
    private var state = runCatching {
        WatchView(prefs.getString("plan", null)?.let(WatchPlan::read))
    }.getOrElse { WatchView(error = "감시 경보 예약을 읽지 못했어요. 다시 켜 주세요.") }

    private fun clock() = WatchClock(System.currentTimeMillis(), SystemClock.elapsedRealtime(),
        runCatching { Settings.Global.getInt(context.contentResolver, Settings.Global.BOOT_COUNT, -1) }.getOrDefault(-1))

    private fun intent() = PendingIntent.getBroadcast(context, 102, Intent(context, WatchdogReceiver::class.java),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    private fun canSchedule() = Build.VERSION.SDK_INT < 31 || manager.canScheduleExactAlarms()

    fun checkReady() {
        if (!BuildConfig.FCM_CONFIGURED) throw WatchError("원격 수신을 지원하는 앱이 필요해요.")
        if (!canSchedule()) throw WatchError("알람 및 리마인더 접근을 허용해 주세요.")
        val nm = context.getSystemService(NotificationManager::class.java)
        if (!nm.areNotificationsEnabled() ||
            (nm.getNotificationChannel(AlarmNotifications.CHANNEL)?.importance ?: 0) < NotificationManager.IMPORTANCE_HIGH)
            throw WatchError("기기 알림과 반복 가격 알람 채널을 높은 중요도로 허용해 주세요.")
    }

    fun view(): WatchView = synchronized(repo) {
        if (state.plan != null && !canSchedule()) state.copy(error = "정확한 알람 접근이 없어 예약이 중단됐어요.")
        else state
    }

    fun arm(reply: JSONObject, id: String, watch: String, minutes: Int, end: Long) = synchronized(repo) {
        checkReady()
        check(activeSession() == id && repo.usable)
        val clock = clock()
        val plan = WatchPlan.begin(reply, id, watch, minutes, end, clock).reconcile(repo.snapshot.value, clock.wall)
        if (plan.dueAt == null) throw WatchError("정규장과 기상 알람의 남은 감시 시간이 대기 시간보다 길어야 해요.")
        apply(plan, clock, force = true)
        state.error?.let { throw WatchError(it) }
    }

    // A failed durable write must be visible. The KTX edit helper discards commit's result.
    private fun persist(plan: WatchPlan?): Boolean {
        val editor = prefs.edit()
        if (plan == null) editor.remove("plan") else editor.putString("plan", plan.json())
        return editor.commit()
    }

    fun clear(): WatchPlan? = synchronized(repo) {
        val old = state.plan
        if (state != WatchView()) {
            state = WatchView()
            val ok = persist(null)
            runCatching { manager.cancel(intent()) }
            if (!ok) state = WatchView(error = "예약 해제 저장 실패 · 다시 확인해 주세요.")
        }
        old
    }

    private fun apply(plan: WatchPlan, clock: WatchClock, force: Boolean) {
        val previous = state
        if (!force && previous.plan == plan && previous.error == null) return
        val due = plan.dueAt
        val saved = previous.plan == plan && previous.error == null || persist(plan)
        val error = try {
            if (due == null) manager.cancel(intent())
            else if (force || previous.plan?.dueAt != due || previous.error != null) {
                if (!canSchedule()) throw SecurityException()
                val at = clock.elapsed + (due - plan.now(clock)).coerceAtLeast(0)
                manager.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, intent())
            }
            if (saved) null else "예약 저장 실패 · 앱이 종료되면 복구할 수 없어요."
        } catch (_: Exception) {
            "정확한 알람 예약 실패 · 알람 및 리마인더 접근을 확인해 주세요."
        }
        state = WatchView(plan, error)
    }

    fun refresh(data: Map<String, String>? = null, fired: Boolean = false, restore: Boolean = false) {
        val play = synchronized(repo) {
            val old = state.plan ?: return
            if (old.session != activeSession() || !repo.connection.value.configured) {
                clear()
                return
            }
            val clock = clock()
            val base = old.rebase(clock)
            val now = base.now(clock)
            var plan = base.reconcile(repo.snapshot.value, now)
            if (now >= plan.end || plan.targets.isEmpty()) {
                clear()
                return
            }
            if (data != null) plan = plan.renew(data, now)
            // The intent is only a wakeup. A callback racing renewal, OFF, or
            // a different night never has independent authority to ring.
            val result = if (fired) plan.expire(now) else null
            if (result != null) {
                val (next, event) = result
                val inserted = repo.recordWatchdog(event)
                apply(next, clock, force = true)
                inserted || repo.snapshot.value.events.any {
                    it.event.eventId == event.eventId && !it.dismissed && it.playbackRequestedAt == 0L
                }
            } else {
                apply(plan, clock, force = fired || restore || base.anchor != old.anchor)
                false
            }
        }
        if (play) {
            AlarmNotifications.show(context)
            AlarmController.start(context)
        }
    }
}
