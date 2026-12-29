package com.stocksleep.app.network

import kotlinx.coroutines.*

/**
 * One in-process owner for foreground, WorkManager, token, push and mutation signals.
 * Never call into the repository while holding the pump's monitor (repository callbacks signal us).
 */
internal class SyncPump(private val scope: CoroutineScope, private val engine: SyncEngine) {
    private var active: CompletableDeferred<Boolean>? = null
    private var runningFull = false
    private var needFull = false
    private var signalled = false

    @Synchronized fun request(full: Boolean, barrier: Boolean = false): Deferred<Boolean> {
        val prior = active
        if (prior != null) {
            if (full && (!runningFull || barrier)) needFull = true
            if (!full) signalled = true
            return prior
        }
        val result = CompletableDeferred<Boolean>()
        active = result
        needFull = full
        scope.launch { drain(result) }
        return result
    }

    private fun drain(result: CompletableDeferred<Boolean>) {
        try {
            while (true) {
                val full = synchronized(this) {
                    signalled = false
                    runningFull = needFull
                    needFull = false
                    runningFull
                }
                val ok = engine.run(full)
                val done = synchronized(this) {
                    if (needFull || signalled) false
                    else { active = null; true }
                }
                if (done) {
                    result.complete(ok)
                    return
                }
            }
        } catch (e: Exception) {
            synchronized(this) { if (active === result) active = null }
            result.complete(false)
        }
    }
}
