package com.stocksleep.app.network

import com.stocksleep.app.core.AlarmEvent
import com.stocksleep.app.core.AlarmRule
import com.stocksleep.app.core.AlarmState
import com.stocksleep.app.core.int64
import org.json.JSONObject
import java.security.MessageDigest
import java.util.UUID

internal val watchMinutes = listOf(5, 10, 15, 30)

internal fun AlarmRule.watchKey(): String {
    val bytes = MessageDigest.getInstance("SHA-256").digest("$id/$version/$activationId".toByteArray())
    val hex = "0123456789abcdef"
    return buildString {
        for (i in 0 until 16) {
            append(hex[bytes[i].toInt().ushr(4) and 15])
            append(hex[bytes[i].toInt() and 15])
        }
    }
}

internal fun watchRequest(session: String, watch: String, enabled: Boolean) =
    JSONObject().put("night", JSONObject().put("op", "watchdog").put("session_id", checkedId(session))
        .put("watch_id", checkedId(watch)).put("enabled", enabled))

internal data class WatchTarget(val from: Long, val until: Long, val confirmed: Long = 0, val warned: Long = 0)

internal data class WatchClock(val wall: Long, val elapsed: Long, val boot: Int)

internal data class WatchPlan(
    val session: String, val watch: String, val start: Long, val end: Long, val minutes: Int,
    val anchor: WatchClock, val targets: Map<String, WatchTarget> = emptyMap(),
    val incident: String = UUID.randomUUID().toString()
) {
    init {
        require(minutes in watchMinutes && start > 0 && end > start && end - start <= 12 * 3_600_000L)
        checkedId(session)
        checkedId(watch)
        require(UUID.fromString(incident).toString() == incident)
    }

    // During this boot, changing the wall clock never buys extra time.
    fun rebase(clock: WatchClock): WatchPlan =
        if (clock.boot != anchor.boot || clock.elapsed < anchor.elapsed) copy(anchor = clock) else this
    fun now(clock: WatchClock) = anchor.wall + (clock.elapsed - anchor.elapsed)

    fun reconcile(state: AlarmState, now: Long): WatchPlan {
        val next = mutableMapOf<String, WatchTarget>()
        for (rule in state.rules) {
            if (!rule.enabled || rule.deleted || rule.options?.action != null) continue
            // A readback can report "triggered" before the price event reaches
            // this phone. Only a local handoff or dismissal ends that watch.
            if (rule.serverTriggered && state.events.any {
                !it.event.isLocalOnly && it.event.ruleId == rule.id && it.event.activationId == rule.activationId &&
                    it.event.ruleVersion == rule.version && (it.dismissed || it.playbackRequestedAt > 0 || it.audioStartedAt > 0)
            }) continue
            val key = rule.watchKey()
            val until = minOf(end, rule.options?.endAt ?: end)
            val from = maxOf(start, rule.options?.startAt ?: start, targets[key]?.from ?: now)
            if (until > now && from < until) next[key] = targets[key] ?: WatchTarget(from, until)
        }
        return copy(targets = next)
    }

    private fun deadline(t: WatchTarget) = maxOf(t.from, t.confirmed) + minutes * 60_000L
    private fun scheduled(t: WatchTarget) = t.warned == 0L && deadline(t) < t.until
    val dueAt get() = targets.values.filter(::scheduled).minOfOrNull(::deadline)
    fun renew(data: Map<String, String>, now: Long): WatchPlan {
        if (data["kind"] != "watchdog" || data["session_id"] != session || data["watch_id"] != watch) return this
        val checked = data["checked_at"]?.toLongOrNull() ?: return this
        val valid = data["valid_until"]?.toLongOrNull() ?: return this
        if (checked !in start until end || checked > now + 15_000 || now >= valid ||
            valid !in (checked + 1)..minOf(end, checked + 75_000)) return this
        val keys = data["rules"]?.split(',')?.toSet() ?: return this
        return copy(targets = targets.mapValues { (key, t) ->
            if (key !in keys || checked !in t.from until t.until || checked <= maxOf(t.confirmed, t.warned) ||
                (scheduled(t) && deadline(t) <= now)) t
            else t.copy(confirmed = checked, warned = 0)
        })
    }

    fun expire(now: Long): Pair<WatchPlan, AlarmEvent>? {
        if (now !in start until end) return null
        val affected = targets.filterValues { scheduled(it) && now >= deadline(it) && now < it.until }
        if (affected.isEmpty()) return null
        val updated = copy(targets = targets.mapValues { (key, t) ->
            if (key in affected) t.copy(warned = now) else t
        }, incident = UUID.randomUUID().toString())
        val event = AlarmEvent("watchdog-$incident", "__watchdog__", 1, session, "WATCHDOG",
            "1", "1", "lte", now, now, end, isWatchdog = true)
        return updated to event
    }

    fun json(): String {
        val rows = JSONObject()
        targets.forEach { (key, t) ->
            rows.put(key, JSONObject().put("from", t.from).put("until", t.until)
                .put("confirmed", t.confirmed).put("warned", t.warned))
        }
        return JSONObject().put("session", session).put("watch", watch).put("start", start).put("end", end)
            .put("minutes", minutes).put("wall", anchor.wall).put("elapsed", anchor.elapsed).put("boot", anchor.boot)
            .put("targets", rows).put("incident", incident).toString()
    }

    companion object {
        fun begin(reply: JSONObject, session: String, watch: String, minutes: Int, sessionEnd: Long,
                  clock: WatchClock): WatchPlan {
            require(reply.get("enabled") == true && reply.get("session_id") == session && reply.get("watch_id") == watch)
            val checked = requireNotNull(reply.int64("checked_at"))
            val start = requireNotNull(reply.int64("starts_at"))
            val end = requireNotNull(reply.int64("ends_at"))
            require(checked in (clock.wall - 75_000)..(clock.wall + 15_000) && checked <= start &&
                end <= sessionEnd && end > clock.wall && end <= checked + 12 * 3_600_000L)
            return WatchPlan(session, watch, start, end, minutes, clock)
        }

        fun read(json: String): WatchPlan = with(JSONObject(json)) {
            val rows = getJSONObject("targets")
            WatchPlan(getString("session"), getString("watch"), getLong("start"), getLong("end"), getInt("minutes"),
                WatchClock(getLong("wall"), getLong("elapsed"), getInt("boot")),
                rows.keys().asSequence().associateWith { key ->
                    val t = rows.getJSONObject(key)
                    WatchTarget(t.getLong("from"), t.getLong("until"), t.getLong("confirmed"), t.getLong("warned"))
                }, getString("incident"))
        }
    }
}
