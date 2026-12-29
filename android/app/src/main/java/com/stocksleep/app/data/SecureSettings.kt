package com.stocksleep.app.data

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import com.stocksleep.app.BuildConfig
import com.stocksleep.app.core.ConnectionSettings
import com.stocksleep.app.core.Validation
import org.json.JSONObject
import java.security.KeyStore
import java.util.UUID
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Device bearer, Sites key and FCM token never enter logs, backups or rule snapshots. */
class SecureSettings(context: Context) {
    private val prefs = context.getSharedPreferences("pairing_encrypted", Context.MODE_PRIVATE)
    private val alias = "stocksleep.pairing.v1"
    private fun key(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(alias, null) as? SecretKey)?.let { return it }
        return KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore").apply {
            init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build())
        }.generateKey()
    }
    @Synchronized private fun read(): JSONObject {
        val encoded = prefs.getString("ciphertext", null) ?: return JSONObject()
        val parts = encoded.split(":", limit = 2)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, Base64.decode(parts[0], Base64.NO_WRAP)))
        return JSONObject(cipher.doFinal(Base64.decode(parts[1], Base64.NO_WRAP)).toString(Charsets.UTF_8))
    }
    @Synchronized private fun write(json: JSONObject) {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding").apply { init(Cipher.ENCRYPT_MODE, key()) }
        val encoded = Base64.encodeToString(cipher.iv, Base64.NO_WRAP) + ":" + Base64.encodeToString(cipher.doFinal(json.toString().toByteArray(Charsets.UTF_8)), Base64.NO_WRAP)
        check(prefs.edit().putString("ciphertext", encoded).commit()) { "연결 설정을 저장하지 못했어요." }
    }
    @Synchronized fun connection(): ConnectionSettings {
        val json = read()
        var id = json.optString("deviceId")
        if (id.isBlank()) { id = UUID.randomUUID().toString(); write(json.put("deviceId", id)) }
        return ConnectionSettingsFields.read { json.optString(it) }
    }
    @Synchronized fun saveConnection(settings: ConnectionSettings) {
        val validated = Validation.connection(settings, BuildConfig.DEBUG)
        val json = read()
        ConnectionSettingsFields.write(validated) { name, value -> json.put(name, value) }
        write(json)
    }
    @Synchronized fun fcmToken(): String = read().optString("fcmToken")
    @Synchronized fun saveFcmToken(token: String) { write(read().put("fcmToken", token)) }
    fun isPrepared(): Boolean = prefs.getBoolean("prepared", false)
    fun setPrepared() { prefs.edit().putBoolean("prepared", true).apply() }
}

/** The encrypted payload keeps its old fields; a missing Sites field loads as an empty key. */
internal object ConnectionSettingsFields {
    fun read(text: (String) -> String): ConnectionSettings = ConnectionSettings(text("serverUrl"), text("deviceId"), text("deviceToken"), text("sitesAccessToken"))
    fun write(settings: ConnectionSettings, text: (String, String) -> Unit) {
        text("serverUrl", settings.serverUrl); text("deviceId", settings.deviceId)
        text("deviceToken", settings.deviceToken); text("sitesAccessToken", settings.sitesAccessToken)
    }
}
