package com.stocksleep.app.network

import com.stocksleep.app.core.ConnectionSettings
import org.junit.Assert.*
import org.junit.Test
import java.net.HttpURLConnection
import java.net.URI
import java.util.UUID

class ApiConnectionPolicyTest {
    private val plain = ConnectionSettings("https://example.com/stocksleep", "device-1", "device-bearer")
    private val sites = ConnectionSettings("https://demo.example.chatgpt.site", "device-1", "device-bearer", "s".repeat(32))

    private class ObservedConnection(target: URI): HttpURLConnection(target.toURL()) {
        var credentialsSet = 0
        override fun connect() { error("Unit tests must not open a network connection") }
        override fun disconnect() {}
        override fun usingProxy(): Boolean = false
        override fun setRequestProperty(key: String, value: String) {
            if (key == "Authorization" || key == "OAI-Sites-Authorization") {
                assertFalse("Redirect following must be disabled before applying credentials", instanceFollowRedirects)
                credentialsSet++
            }
            super.setRequestProperty(key, value)
        }
    }

    private fun connection(settings: ConnectionSettings, method: String, path: String): ObservedConnection =
        prepareApiConnection(settings, method, path, false) { ObservedConnection(it) } as ObservedConnection

    @Test fun legacyRequestsKeepApiPrefixDeviceBearerAndExistingTimeout() {
        val request = connection(plain, "GET", "/v1/instruments?q=SES%20A")
        assertEquals("https://example.com/stocksleep/v1/instruments?q=SES%20A", request.url.toString())
        assertEquals("GET", request.requestMethod)
        assertEquals("Bearer device-bearer", request.getRequestProperty("Authorization"))
        assertNull(request.getRequestProperty("OAI-Sites-Authorization"))
        assertEquals("application/json", request.getRequestProperty("Accept"))
        assertEquals(8_000, request.connectTimeout)
        assertEquals(10_000, request.readTimeout)
        assertFalse(request.instanceFollowRedirects)
        assertEquals(1, request.credentialsSet)
    }

    @Test fun sitesRequestsUseSeparateCredentialsAndOutlastRelayWait() {
        val request = connection(sites, "PUT", "/v1/devices/device-1")
        assertEquals("${sites.serverUrl}/v1/devices/device-1", request.url.toString())
        assertEquals("PUT", request.requestMethod)
        assertEquals("Bearer ${sites.deviceToken}", request.getRequestProperty("Authorization"))
        assertEquals("Bearer ${sites.sitesAccessToken}", request.getRequestProperty("OAI-Sites-Authorization"))
        assertEquals(25_000, request.readTimeout)
        assertFalse(request.instanceFollowRedirects)
        assertEquals(2, request.credentialsSet)
    }

    @Test fun eachHttpCallGetsItsOwnValidRequestId() {
        val first = connection(sites, "POST", "/v1/events/event-1/ack").getRequestProperty("X-StockSleep-Request-Id")
        val second = connection(sites, "POST", "/v1/events/event-1/ack").getRequestProperty("X-StockSleep-Request-Id")
        assertEquals(first, UUID.fromString(first).toString())
        assertEquals(second, UUID.fromString(second).toString())
        assertNotEquals(first, second)
        assertNotNull(connection(plain, "GET", "/health").getRequestProperty("X-StockSleep-Request-Id"))
    }

    @Test fun invalidOriginsAndCredentialsFailBeforeOpeningAnyConnection() {
        val rejected = listOf(sites.copy(serverUrl = "https://example.com"), sites.copy(serverUrl = "https://demo.example.chatgpt.site.evil.example"),
            sites.copy(serverUrl = "https://user@demo.example.chatgpt.site"), sites.copy(serverUrl = "${sites.serverUrl}?secret=yes"),
            sites.copy(serverUrl = "${sites.serverUrl}#fragment"), sites.copy(sitesAccessToken = ""), sites.copy(sitesAccessToken = "s".repeat(31)),
            sites.copy(sitesAccessToken = "${sites.sitesAccessToken}\r\n"), plain.copy(deviceToken = ""), plain.copy(deviceToken = "bearer\r\nInjected: yes"))
        rejected.forEach { settings ->
            var opened = false
            assertThrows(Exception::class.java) {
                prepareApiConnection(settings, "GET", "/health", false) { opened = true; ObservedConnection(it) }
            }
            assertFalse(opened)
        }
    }

    @Test fun requestTargetCannotChangeTheOriginOrAttachAFragment() {
        listOf("@other.example/health", ":8443/health", "/health#fragment").forEach { path ->
            var opened = false
            assertThrows(IllegalArgumentException::class.java) {
                prepareApiConnection(sites, "GET", path, false) { opened = true; ObservedConnection(it) }
            }
            assertFalse(opened)
        }
    }

    @Test fun aConnectionFactoryCannotMoveCredentialsToAnotherOrigin() {
        val unexpected = ObservedConnection(URI("https://other.example/health"))
        assertThrows(IllegalArgumentException::class.java) {
            prepareApiConnection(sites, "GET", "/health", false) { unexpected }
        }
        assertEquals(0, unexpected.credentialsSet)
        assertNull(unexpected.getRequestProperty("Authorization"))
        assertNull(unexpected.getRequestProperty("OAI-Sites-Authorization"))
    }

    @Test fun pcOfflineAndRelayTimeoutsHaveDistinctStatusMessages() {
        assertEquals("Sites 연결됨 · PC 연결 필요", connectionHealthStatus(true, true, true, true, false))
        assertEquals("Sites 연결됨 · PC 연결 필요", connectionHealthStatus(false, false, false, false, false))
        assertEquals("PC 연결 또는 시세 공급자 준비 확인 필요", apiErrorMessage(503))
        assertEquals("PC 응답 지연 · 연결을 다시 확인해 주세요.", apiErrorMessage(504))
        assertEquals("서버 규칙 버전 충돌 · 확인 필요", apiErrorMessage(409))
    }

    @Test fun serversWithoutRelayHealthKeepExistingReadinessSemantics() {
        assertEquals("동기화 확인 필요", connectionHealthStatus(false, true, true, true, null))
        assertEquals("규칙 저장 가능 · 원격 수신 미설정", connectionHealthStatus(true, false, true, true, null))
        assertEquals("FCM 기기 등록 확인 필요", connectionHealthStatus(true, true, false, true, null))
        assertEquals("서버 연결됨 · 시세 감시 준비 확인 필요", connectionHealthStatus(true, true, true, false, null))
        assertEquals("서버 응답 확인 · 감시 상태는 각 알람에 표시", connectionHealthStatus(true, true, true, true, null))
    }
}
