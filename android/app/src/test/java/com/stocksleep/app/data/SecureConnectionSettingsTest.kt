package com.stocksleep.app.data

import com.stocksleep.app.core.ConnectionSettings
import org.junit.Assert.*
import org.junit.Test

class SecureConnectionSettingsTest {
    @Test fun previousEncryptedPayloadFieldsLoadWithoutAKeyMigration() {
        val stored = mapOf("serverUrl" to "https://example.com", "deviceId" to "device-1", "deviceToken" to "legacy-bearer", "fcmToken" to "separate-fcm")
        val loaded = ConnectionSettingsFields.read { stored[it].orEmpty() }
        assertEquals(ConnectionSettings("https://example.com", "device-1", "legacy-bearer"), loaded)
        assertTrue(loaded.configured)
    }

    @Test fun legacySitesPayloadWithoutAccessKeyRemainsUnconfigured() {
        val stored = mapOf("serverUrl" to "https://demo.example.chatgpt.site", "deviceId" to "device-1", "deviceToken" to "legacy-bearer")
        val loaded = ConnectionSettingsFields.read { stored[it].orEmpty() }
        assertEquals("", loaded.sitesAccessToken)
        assertFalse(loaded.configured)
    }

    @Test fun connectionUpdateKeepsFcmAndOtherEncryptedFieldsAndCanClearSitesKey() {
        val stored = mutableMapOf("fcmToken" to "separate-fcm", "otherStoredField" to "preserved")
        val settings = ConnectionSettings("https://demo.example.chatgpt.site", "device-1", "device-bearer", "s".repeat(32))
        ConnectionSettingsFields.write(settings) { name, value -> stored[name] = value }
        assertEquals(settings, ConnectionSettingsFields.read { stored[it].orEmpty() })
        val changedServer = ConnectionSettings("https://example.com", settings.deviceId, settings.deviceToken)
        ConnectionSettingsFields.write(changedServer) { name, value -> stored[name] = value }
        assertEquals(changedServer, ConnectionSettingsFields.read { stored[it].orEmpty() })
        assertEquals("", stored["sitesAccessToken"])
        assertEquals("separate-fcm", stored["fcmToken"])
        assertEquals("preserved", stored["otherStoredField"])
    }
}
