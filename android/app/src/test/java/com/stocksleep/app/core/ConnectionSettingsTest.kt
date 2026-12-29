package com.stocksleep.app.core

import org.junit.Assert.*
import org.junit.Test

class ConnectionSettingsTest {
    private val sitesUrl = "https://demo.example.chatgpt.site"
    private val sitesKey = "s".repeat(32)
    private val plain = ConnectionSettings("https://example.com", "device-1", "device-bearer")
    private val sites = plain.copy(serverUrl = sitesUrl, sitesAccessToken = sitesKey)

    @Test fun legacyThreeFieldConnectionStillWorksWithoutSitesCredential() {
        assertEquals("", plain.sitesAccessToken)
        assertTrue(plain.configured)
        assertEquals(plain, Validation.connection(plain, false))
        assertFalse(ConnectionSettings().configured)
    }

    @Test fun privateSitesNeedsItsOwnCredential() {
        val missingKey = plain.copy(serverUrl = sitesUrl)
        assertFalse(missingKey.configured)
        assertThrows(IllegalArgumentException::class.java) { Validation.connection(missingKey, false) }
        assertTrue(sites.configured)
        assertEquals(sites, Validation.connection(sites, false))
        assertNotEquals(sites.deviceToken, sites.sitesAccessToken)
    }

    @Test fun sitesCredentialCannotBeStoredForAnotherHostOrAnUnconfiguredServer() {
        listOf("https://example.com", "https://chatgpt.site", "https://demo.example.chatgpt.site.evil.example", "").forEach { url ->
            val wrongOrigin = sites.copy(serverUrl = url)
            assertFalse(wrongOrigin.configured)
            assertThrows(IllegalArgumentException::class.java) { Validation.connection(wrongOrigin, false) }
        }
    }

    @Test fun sitesAddressesAreHttpsOriginsWithoutEmbeddedSecretsOrExtraUrlParts() {
        assertEquals(sitesUrl, Validation.serverUrl(" $sitesUrl/ ", false))
        assertTrue(Validation.isSitesServerUrl(sitesUrl))
        assertTrue(Validation.isSitesServerUrl("https://DEMO.EXAMPLE.CHATGPT.SITE"))
        listOf("http://demo.example.chatgpt.site", "$sitesUrl/path", "$sitesUrl?", "$sitesUrl?q=private",
            "$sitesUrl#fragment", "https://user@demo.example.chatgpt.site").forEach { url ->
            assertThrows(IllegalArgumentException::class.java) { Validation.connection(sites.copy(serverUrl = url), true) }
        }
        assertFalse(Validation.isSitesServerUrl("https://demo.example.chatgpt.site.evil.example"))
        assertFalse(Validation.isSitesServerUrl("https://chatgpt.site"))
    }

    @Test fun blankShortWhitespaceAndHeaderInjectionKeysAreRejectedBeforeSaving() {
        listOf("", "s".repeat(31), " ".repeat(32), "$sitesKey ", "$sitesKey\r", "$sitesKey\n", "$sitesKey\t",
            "$sitesKey\u00a0", "$sitesKey\u0000").forEach { key ->
            val invalid = sites.copy(sitesAccessToken = key)
            assertFalse(invalid.configured)
            val failure = assertThrows(IllegalArgumentException::class.java) { Validation.connection(invalid, false) }
            if (key.isNotEmpty()) assertFalse(failure.message.orEmpty().contains(key))
        }
        assertEquals(sitesKey, Validation.sitesAccessToken(sitesKey))
        assertEquals("", Validation.sitesAccessToken("")) // Empty remains valid for a normal server.
    }

    @Test fun existingServerPrefixAndDebugLoopbackContractsRemainAvailable() {
        val prefixed = plain.copy(serverUrl = "https://example.com/stocksleep/")
        assertEquals("https://example.com/stocksleep", Validation.connection(prefixed, false).serverUrl)
        val loopback = plain.copy(serverUrl = "http://127.0.0.1:8000")
        assertEquals(loopback, Validation.connection(loopback, true))
        assertThrows(IllegalArgumentException::class.java) { Validation.connection(loopback, false) }
        listOf("\rdevice-bearer", "device-bearer\n", "device\r\nbearer").forEach { bearer ->
            assertThrows(IllegalArgumentException::class.java) { Validation.connection(plain.copy(deviceToken = bearer), false) }
        }
        assertFalse(plain.copy(deviceToken = "").configured)
    }

    private fun activeSnapshot(): AlarmState {
        val rule = AlarmRule("rule-1", "SES", "0.70", enabled = true, version = 7, activationId = "active-1",
            syncState = "synced", instrumentValidated = true, monitoring = true, lastSyncAt = 123, serverTriggered = true)
        val event = AlarmEvent("event-1", rule.id, rule.version, rule.activationId, rule.symbol, rule.targetPrice,
            "0.69", rule.direction, 100, 110, 300_110)
        return AlarmState(rules = listOf(rule), events = listOf(StoredEvent(event, receivedAt = 120, playbackRequestedAt = 125, audioStartedAt = 130)),
            pendingAcks = listOf(PendingAck(event.eventId, "received", sites.serverUrl, sites.deviceId)), scheduledTestId = "scheduled-1",
            scheduledTestAt = 200, scheduledTestSound = "sound-1", lastSoundConfirmedAt = 90, diagnostic = "kept")
    }

    @Test fun rotatingOnlySitesKeyPreservesActivePairingPlaybackRulesAndAcks() {
        val state = activeSnapshot()
        val rotated = sites.copy(sitesAccessToken = "r".repeat(32))
        assertNotEquals(sites, rotated)
        assertTrue(rotated.samePairingAs(sites))
        val next = rotated.stateForConnectionChange(sites, state) { error("Key rotation must not create an activation") }
        assertSame(state, next)
        assertEquals(state.rules.single().activationId, next.rules.single().activationId)
        assertEquals(state.ringing, next.ringing)
        assertEquals(state.pendingAcks, next.pendingAcks)
    }

    @Test fun changingAnyOriginalPairingFieldRetainsPriorInvalidationBehavior() {
        val state = activeSnapshot()
        listOf(sites.copy(serverUrl = "https://other.example.chatgpt.site"), sites.copy(deviceId = "device-2"),
            sites.copy(deviceToken = "replacement-device-bearer")).forEach { changed ->
            assertFalse(changed.samePairingAs(sites))
            var activation = 0
            val next = changed.stateForConnectionChange(sites, state) { "new-${++activation}" }
            assertTrue(next.ringing.isEmpty())
            assertTrue(next.events.single().dismissed)
            assertFalse(next.rules.single().enabled)
            assertEquals(state.rules.single().version + 2, next.rules.single().version)
            assertNotEquals(state.rules.single().activationId, next.rules.single().activationId)
            assertEquals("pending", next.rules.single().syncState)
            assertFalse(next.rules.single().monitoring)
            assertFalse(next.rules.single().serverTriggered)
            assertEquals(0L, next.rules.single().lastSyncAt)
            assertEquals("", next.scheduledTestId)
            assertTrue(next.pendingAcks.contains(PendingAck("event-1", "dismissed")))
            assertEquals(state.pendingAcks.single(), next.pendingAcks.first())
        }
    }
}
