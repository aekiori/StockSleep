package com.stocksleep.app.network

import com.stocksleep.app.BuildConfig
import com.stocksleep.app.core.ConnectionSettings
import com.stocksleep.app.core.Validation
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URI
import java.net.URLEncoder
import java.util.UUID
import org.json.JSONObject

internal fun interface SyncTransport {
    fun request(settings: ConnectionSettings, method: String, path: String, body: JSONObject?): String
}

internal object StockHttp : SyncTransport {
    override fun request(settings: ConnectionSettings, method: String, path: String, body: JSONObject?): String {
        val connection = prepareApiConnection(settings, method, path, BuildConfig.DEBUG)
        try {
            if (body != null) {
                connection.doOutput = true; connection.setRequestProperty("Content-Type", "application/json")
                connection.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
            val code = connection.responseCode
            if (code !in 200..299) throw httpFailure(code, method, path) { connection.errorStream }
            return connection.inputStream.use { it.readBytes().toString(Charsets.UTF_8) }
        } finally { connection.disconnect() }
    }
}
internal fun part(value: String): String = URLEncoder.encode(value, "UTF-8")
internal class ApiException(val code: Int, val ruleListTooLarge: Boolean = false): Exception()

// The PC emits exactly this envelope. Sites preserves its status and JSON body. Never keep
// the body in an exception or treat an unrelated gateway error as an instruction to retry.
// Keep this exact match independent of Android's ICU regex engine and permissive JSON parser.
private fun isOversizedRuleList(body: String): Boolean {
    var position = 0
    fun skipWhitespace() {
        while (position < body.length && body[position] in " \t\r\n") position++
    }
    fun take(token: String): Boolean {
        skipWhitespace()
        if (!body.startsWith(token, position)) return false
        position += token.length
        return true
    }
    if (!take("{") || !take("\"detail\"") || !take(":") ||
        !take("\"Core response too large\"") || !take("}")) return false
    skipWhitespace()
    return position == body.length
}

internal fun httpFailure(code: Int, method: String, path: String, error: () -> InputStream?): ApiException {
    if (code != 502 || method != "GET" || path != "/v1/rules") return ApiException(code)
    val matched = runCatching {
        error()?.use { stream ->
            val bytes = ByteArray(257)
            var size = 0
            while (size < bytes.size) {
                val n = stream.read(bytes, size, bytes.size - size)
                if (n < 0) break
                if (n == 0) return@use false
                size += n
            }
            size < bytes.size && isOversizedRuleList(String(bytes, 0, size, Charsets.UTF_8))
        } == true
    }.getOrDefault(false)
    return ApiException(code, matched)
}

internal fun safeError(failure: Exception): String = when (failure) {
        is ApiException -> apiErrorMessage(failure.code)
        else -> "연결 또는 동기화 확인 필요" // Exception URLs and bodies may contain secrets; never surface them.
    }
/** Validate and bind credentials before any network I/O, including request-body writes. */
internal fun prepareApiConnection(settings: ConnectionSettings, method: String, path: String, allowDebugLoopback: Boolean,
                                 openConnection: (URI) -> HttpURLConnection = { it.toURL().openConnection() as HttpURLConnection }): HttpURLConnection {
    val validated = Validation.connection(settings, allowDebugLoopback)
    check(validated.configured) { "서버 연결을 먼저 설정해 주세요." }
    val base = URI(validated.serverUrl)
    val target = URI(validated.serverUrl + path)
    fun sameOrigin(uri: URI): Boolean = uri.scheme == base.scheme && uri.host.equals(base.host, ignoreCase = true) && uri.port == base.port &&
        uri.userInfo == null && uri.fragment == null
    require(sameOrigin(target)) { "요청 주소가 연결된 서버와 일치하지 않아요." }
    val connection = openConnection(target)
    require(sameOrigin(connection.url.toURI())) { "요청 주소가 연결된 서버와 일치하지 않아요." }
    return connection.apply {
        instanceFollowRedirects = false // Both credentials remain bound to the configured origin.
        requestMethod = method; connectTimeout = 8_000
        readTimeout = if (Validation.isSitesServerUrl(validated.serverUrl)) 25_000 else 10_000
        setRequestProperty("Authorization", "Bearer ${validated.deviceToken}")
        if (validated.sitesAccessToken.isNotEmpty()) setRequestProperty("OAI-Sites-Authorization", "Bearer ${validated.sitesAccessToken}")
        setRequestProperty("X-StockSleep-Request-Id", UUID.randomUUID().toString())
        setRequestProperty("Accept", "application/json")
    }
}


internal fun apiErrorMessage(code: Int): String = when (code) {
    401, 403 -> "기기 인증 또는 Sites 연결 키를 확인해 주세요."
    409 -> "서버 규칙 버전 충돌 · 확인 필요"
    503 -> "PC 연결 또는 시세 공급자 준비 확인 필요"
    504 -> "PC 응답 지연 · 연결을 다시 확인해 주세요."
    else -> "서버 응답 오류 ($code)"
}
