package com.stocksleep.app.network

import java.io.ByteArrayInputStream
import java.util.regex.Pattern
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class StockHttpHotfixTest {
    private val envelope = """{"detail":"Core response too large"}"""

    private fun matches(body: String) = httpFailure(502, "GET", "/v1/rules") {
        body.byteInputStream()
    }.ruleListTooLarge

    @Test fun startupUtilitiesDoNotRequireACompiledPattern() {
        // A desktop JVM accepted the 0.5.0 initializer that crashed Android ICU before any HTTP I/O.
        // Guard this specific initialization dependency even on the host JVM.
        val facade = Class.forName("com.stocksleep.app.network.StockHttpKt", false, javaClass.classLoader)
        assertFalse(facade.declaredFields.any { it.type == Regex::class.java || it.type == Pattern::class.java })
        assertEquals("A%2FB", part("A/B"))
        assertEquals("서버 응답 오류 (502)", safeError(ApiException(502)))
    }

    @Test fun onlyExactSingleDetailWithJsonWhitespaceMatches() {
        assertTrue(matches(envelope))
        assertTrue(matches("\r\n{\t\"detail\" \r:\n \"Core response too large\"\t}\r\n"))
        listOf("", "{}", envelope.dropLast(1), envelope + "}", "{" + envelope, envelope + envelope,
            envelope + "\u0000", "\uFEFF" + envelope, "\u000c" + envelope, "\u000b" + envelope,
            "\u00a0" + envelope, envelope.replace(":", "\u000c:"), envelope.replace(" ", "  "),
            envelope.replace("Core", "core"), envelope.replace("detail", "Detail"),
            envelope.replace("detail", "de\\u0074ail"), envelope.replace("large", "large "),
            envelope.replace(":", "::"), envelope.replace("\"", "'"), envelope.replace("}", ",}"),
            envelope.replace("{", "{/*x*/"), envelope.replace("}", ""","detail":"Core response too large"}"""),
            envelope.replace("{", """{"other":0,""")
        ).forEach { assertFalse(it, matches(it)) }
    }

    @Test fun fragmentedReadStillRespectsExactByteLimit() {
        val bytes = envelope.padEnd(256).toByteArray()
        for (content in listOf(bytes, bytes + ' '.code.toByte())) {
            val fragments = object : ByteArrayInputStream(content) {
                override fun read(b: ByteArray, off: Int, len: Int) = super.read(b, off, minOf(len, 3))
            }
            assertEquals(content.size == 256, httpFailure(502, "GET", "/v1/rules") { fragments }.ruleListTooLarge)
        }
    }

    @Test fun onlyRuleListGet502MayEvenReadTheEnvelope() {
        for ((code, method, path) in listOf(
            Triple(502, "GET", "/v1/rules/"), Triple(502, "GET", "/v1/rules?limit=1"),
            Triple(502, "POST", "/v1/rules"), Triple(502, "get", "/v1/rules"),
            Triple(403, "GET", "/v1/rules"), Triple(503, "GET", "/v1/rules")
        )) {
            var read = false
            val result = httpFailure(code, method, path) { read = true; envelope.byteInputStream() }
            assertFalse(read)
            assertFalse(result.ruleListTooLarge)
            assertEquals(code, result.code)
        }
    }
}
