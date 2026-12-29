package com.stocksleep.app.core

import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId

/** Same published session table as server/stocksleep/kis_catalog.py. Do not infer missing years. */
internal object ExchangeTime {
    private val zone = ZoneId.of("America/New_York")
    private val holidays = mapOf(
        2026 to setOf(101,119,216,403,525,619,703,907,1126,1225),
        2027 to setOf(101,118,215,326,531,618,705,906,1125,1224)
    )
    private val earlyClose = mapOf(2026 to setOf(1127,1224), 2027 to setOf(1126))
    private fun bounds(day: LocalDate): Pair<Long, Long>? {
        val closed = holidays[day.year] ?: return null
        val date = day.monthValue * 100 + day.dayOfMonth
        if (day.dayOfWeek.value > 5 || date in closed) return null
        val hour = if (date in earlyClose.getValue(day.year)) 13 else 16
        return day.atTime(9,30).atZone(zone).toInstant().toEpochMilli() to
            day.atTime(hour,0).atZone(zone).toInstant().toEpochMilli()
    }
    fun validOpening(openAt: Long, priorAt: Long): Boolean {
        val day = exchangeDate(openAt)
        if (bounds(day)?.first != openAt) return false
        var prior = day.minusDays(1)
        while (prior.year in holidays) {
            val previous = bounds(prior)
            if (previous != null) return previous.second == priorAt
            prior = prior.minusDays(1)
        }
        return false
    }
    fun next(now: Long): Pair<Long, Long>? {
        var day = Instant.ofEpochMilli(now).atZone(zone).toLocalDate()
        while (day.year in holidays) {
            val result = bounds(day)
            if (result != null && result.second > now) return result
            day = day.plusDays(1)
        }
        return null
    }
}
