package com.stocksleep.app.ui

import android.Manifest
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.os.Build
import android.os.PersistableBundle
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.*
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.core.net.toUri
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.stocksleep.app.BuildConfig
import com.stocksleep.app.StockSleepApp
import com.stocksleep.app.alarm.AlarmController
import com.stocksleep.app.core.AlarmState
import com.stocksleep.app.core.ConnectionSettings
import com.stocksleep.app.core.Validation

@Composable private fun SettingsPage(title: String, back: () -> Unit, root: Boolean = false,
                                     content: @Composable ColumnScope.() -> Unit) {
    PageLayout {
        Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(11.dp)) {
            PageBar(title, back, if (root) "setup_close" else "page_back")
            content()
            Spacer(Modifier.height(22.dp))
        }
    }
}

@Composable private fun Message(message: String) {
    if (message.isNotBlank()) Text(message, style = fonts.bodyMedium, color = palette.primary,
        modifier = Modifier.testTag("setup_message").semantics { liveRegion = LiveRegionMode.Polite })
}

@Composable
internal fun SettingsHome(link: LinkState, missing: List<String>, state: AlarmState, open: (Page) -> Unit, back: () -> Unit) {
    SettingsPage("설정", back, root = true) {
        DetailRow(Mark.Link, "서버 연결", link.label, "server_open") { open(Page.Server) }
        DetailRow(Mark.Shield, "권한과 알림",
            if (missing.isEmpty()) "권한 조건 확인됨" else "${missing.size}개 항목 확인 필요",
            "permissions_open") { open(Page.Permissions) }
        DetailRow(Mark.Bell, "기기 알람 시험",
            if (state.scheduledTestId.isNotBlank()) "시험 예정 · ${time(state.scheduledTestAt)}"
            else "잠금 화면과 소리 확인", "local_test_open") { open(Page.DeviceTest) }
        Note("StockSleep  ${BuildConfig.VERSION_NAME}", Modifier.padding(top = 17.dp, start = 5.dp))
    }
}

@Composable
internal fun PermissionSettings(app: StockSleepApp, resumed: Int, back: () -> Unit) {
    val context = LocalContext.current
    var message by remember { mutableStateOf("") }
    var permissionEpoch by remember { mutableIntStateOf(0) }
    val requestPermission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { permissionEpoch++ }
    val missing = remember(resumed, permissionEpoch) { AlarmController.readiness(context) }
    fun setting(action: String, appSpecific: Boolean = false) {
        runCatching {
            context.startActivity(Intent(action).apply {
                if (appSpecific) data = "package:${context.packageName}".toUri()
                if (action == Settings.ACTION_APP_NOTIFICATION_SETTINGS) putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
            })
        }.onFailure { message = "이 항목은 시스템 설정 앱에서 확인해 주세요." }
    }
    SettingsPage("권한과 알림", back) {
        if (missing.isEmpty()) Note("권한 조건은 충족했어요. 실제 소리와 진동은 기기 시험에서 확인해 주세요.")
        else missing.forEach { Note("• $it") }
        Message(message)
        DetailRow(Mark.Bell, "알림 허용", "알람과 알림 채널", "permission_notifications") {
            if (Build.VERSION.SDK_INT >= 33 && context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != android.content.pm.PackageManager.PERMISSION_GRANTED)
                requestPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
            else setting(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
        }
        if (Build.VERSION.SDK_INT >= 34) DetailRow(Mark.Shield, "전체 화면 알림", "잠금 화면에 알람 표시", "permission_fullscreen") {
            setting(Settings.ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT, true)
        }
        if (Build.VERSION.SDK_INT >= 31) DetailRow(Mark.Bell, "알람 및 리마인더", "기기 시험 예약에 필요해요.", "permission_exact_alarm") {
            setting(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM, true)
        }
        DetailRow(Mark.Moon, "방해금지", "알람 허용 여부 확인", "permission_dnd") {
            val action = "android.settings.ZEN_MODE_SETTINGS"
            setting(if (Intent(action).resolveActivity(context.packageManager) != null) action else Settings.ACTION_SOUND_SETTINGS)
        }
        DetailRow(Mark.Gear, "배터리 제한", "백그라운드 실행 설정", "permission_battery") {
            setting(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)
        }
        AlarmVolumePolicy(app)
    }
}

@Composable
internal fun ServerSettings(app: StockSleepApp, status: String, checkedAt: Long, link: LinkState, back: () -> Unit) {
    val context = LocalContext.current
    val settings by app.repository.connection.collectAsStateWithLifecycle()
    var url by rememberSaveable { mutableStateOf(settings.serverUrl) }
    var device by rememberSaveable { mutableStateOf(settings.deviceId) }
    // Never put a bearer draft in Activity saved-state serialization.
    var token by remember { mutableStateOf("") }
    var sitesToken by remember { mutableStateOf("") }
    val sitesUrl = Validation.isSitesServerUrl(url)
    val sameSitesUrl = sitesUrl && runCatching { Validation.serverUrl(url, BuildConfig.DEBUG) == settings.serverUrl }.getOrDefault(false)
    var message by remember { mutableStateOf("") }

    SettingsPage("서버 연결", back) {
        Text(link.label, style = fonts.titleMedium)
        if (link != LinkState.Stale && status != link.label) Note(status)
        if (checkedAt > 0L) Note("마지막 서버 응답 ${time(checkedAt)}")
        if (settings.configured) TextButton(onClick = { app.sync.syncNow() }, enabled = link != LinkState.Checking,
            modifier = Modifier.testTag("sync_now")) { Text("지금 연결 확인") }
        HorizontalDivider()
        Text("개인 서버", style = fonts.titleMedium)
        Note(if (BuildConfig.FCM_CONFIGURED) "원격 수신 기능이 포함돼요. 기기 등록과 실제 수신은 따로 확인해 주세요."
            else "Firebase 연결 전에는 원격 알람을 받을 수 없어요.")
        OutlinedTextField(url, { url = it }, label = { Text("서버 HTTPS 주소") }, shape = fieldShape, singleLine = true, modifier = Modifier.fillMaxWidth().padding(top = 8.dp).testTag("server_url"))
        OutlinedTextField(device, { device = it }, label = { Text("기기 ID") }, shape = fieldShape, singleLine = true, modifier = Modifier.fillMaxWidth().padding(top = 8.dp).testTag("device_id"))
        OutlinedTextField(token, { token = it }, label = { Text(if (settings.deviceToken.isBlank()) "개인 기기 인증 토큰" else "새 인증 토큰 · 빈칸은 기존 유지") }, visualTransformation = PasswordVisualTransformation(), shape = fieldShape, singleLine = true, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
            modifier = Modifier.fillMaxWidth().padding(top = 8.dp).testTag("device_token"))
        if (sitesUrl) {
            OutlinedTextField(sitesToken, { sitesToken = it }, label = { Text(if (sameSitesUrl && settings.sitesAccessToken.isNotEmpty()) "새 Sites 연결 키 · 빈칸은 기존 유지" else "Sites 연결 키") },
                visualTransformation = PasswordVisualTransformation(), shape = fieldShape, singleLine = true, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                modifier = Modifier.fillMaxWidth().padding(top = 8.dp).testTag("sites_access_token"))
            Text("비공개 Sites에 접근하는 별도 키예요. 기기 인증 토큰과 함께 필요해요. 주소가 바뀌면 새 키를 입력해 주세요.", style = MaterialTheme.typography.bodySmall)
        } else if (settings.sitesAccessToken.isNotEmpty() || sitesToken.isNotEmpty()) {
            Text("Sites 외 주소로 저장하면 Sites 연결 키를 지워요.", style = MaterialTheme.typography.bodySmall)
        }
        PrimaryAction("연결 저장 및 확인", "pair_save") { runCatching {
            val accessToken = if (sitesUrl) sitesToken.ifEmpty { if (sameSitesUrl) settings.sitesAccessToken else "" } else ""
            app.repository.saveConnection(ConnectionSettings(url, device, token.ifBlank { settings.deviceToken }, accessToken))
            token = ""; sitesToken = ""
            if (settings == app.repository.connection.value) app.sync.syncNow()
        }
            .onSuccess { message = "연결 설정을 저장했어요. 서버 응답은 별도로 확인해요." }
            .onFailure { message = if (it is IllegalArgumentException) it.message ?: "연결 입력을 확인해 주세요." else "연결 설정을 저장하지 못했어요." }
        }
        if (BuildConfig.DEBUG && url.startsWith("http://")) Text("DEBUG · 명시적으로 연결한 기기 내부 loopback 시험 주소", style = MaterialTheme.typography.bodySmall)
        if (BuildConfig.FCM_CONFIGURED) TextButton(onClick = {
            val fcm = runCatching { app.repository.secureSettings.fcmToken() }.getOrDefault("")
            if (fcm.isBlank()) { app.refreshFcmToken(); message = "FCM 기기 토큰을 아직 받지 못했어요." }
            else { context.getSystemService(ClipboardManager::class.java).setPrimaryClip(ClipData.newPlainText("StockSleep FCM", fcm).apply {
                if (Build.VERSION.SDK_INT >= 33) description.extras = PersistableBundle().apply { putBoolean("android.content.extra.IS_SENSITIVE", true) }
            }); message = "FCM 기기 토큰을 클립보드에 복사했어요." }
        }, modifier = Modifier.testTag("fcm_copy")) { Text("FCM 기기 토큰 복사") }
        Message(message)
    }
}

@Composable
internal fun DeviceTestSettings(app: StockSleepApp, sound: String, title: String, onSound: () -> Unit, back: () -> Unit) {
    val context = LocalContext.current
    val state by app.repository.snapshot.collectAsStateWithLifecycle()
    val scheduled = state.scheduledTestId.isNotBlank()
    var message by remember { mutableStateOf("") }
    SettingsPage("기기 알람 시험", back) {
        Text("이 기기에서만 울려요", style = fonts.titleLarge)
        Note("LOCAL TEST · 실제 주가 감시와 원격 수신은 따로 확인해야 해요.")
        if (!scheduled) SoundRow(title, onSound)
        Text("예약 10초 뒤 최대 음량과 진동으로 울려요. 직접 끌 때까지 반복해요.", style = fonts.bodyLarge)
        if (scheduled) {
            Text("시험 예정 ${time(state.scheduledTestAt)}", style = fonts.titleMedium)
            PrimaryAction("시험 예약 취소", "local_test_cancel") {
                runCatching { AlarmController.cancelDeviceTest(context) }
                    .onSuccess { message = "시험 예약을 취소했어요." }
                    .onFailure { message = "예약 취소를 확인하지 못했어요." }
            }
        } else {
            PrimaryAction("10초 뒤 시험 예약", "local_test_schedule", app.repository.usable && state.ringing.isEmpty()) {
                runCatching { AlarmController.scheduleDeviceTest(context, 10, sound) }
                    .onSuccess { message = "시험 예약됨 · 10초 안에 화면을 잠가 주세요." }
                    .onFailure { message = "시험을 예약하지 못했어요. 알람 접근을 확인해 주세요." }
            }
        }
        Message(message)
        AlarmVolumePolicy(app)
        Note("마지막 청취 확인 · ${time(state.lastSoundConfirmedAt)}")
        TextButton(onClick = {
            runCatching { app.repository.confirmSoundHeard() }
                .onSuccess { message = "직접 청취 확인 시각을 저장했어요." }
                .onFailure { message = "확인 시각을 저장하지 못했어요." }
        }, enabled = state.events.any { it.audioStartedAt > 0 }, modifier = Modifier.testTag("sound_confirm_heard")) {
            Text("직접 소리와 진동을 확인했어요")
        }
    }
}
