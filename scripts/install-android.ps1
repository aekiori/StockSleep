param(
    [Parameter(Mandatory = $true)][string]$DeviceSerial,
    [string]$AdbExecutable = '',
    [switch]$NoLaunch
)

$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$artifactRoot = Join-Path $repoRoot 'artifacts'
$apkPath = Join-Path $artifactRoot 'StockSleep-debug.apk'
$manifestPath = Join-Path $artifactRoot 'android-build-manifest.json'
if (!$AdbExecutable) { $AdbExecutable = (Get-Command adb -ErrorAction Stop).Source }
if (!(Test-Path -LiteralPath $apkPath) -or !(Test-Path -LiteralPath $manifestPath)) {
    throw 'Run scripts/build-android.ps1 successfully before installing.'
}
$build = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$sha256 = (Get-FileHash -LiteralPath $apkPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($build.sha256 -ne $sha256) { throw 'APK does not match the verified build manifest.' }

function Invoke-DeviceCommand {
    param([string[]]$Arguments)
    $result = & $AdbExecutable -s $DeviceSerial @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) { throw ($result -join "`n") }
    return ($result -join "`n").Trim()
}

if ((Invoke-DeviceCommand -Arguments @('get-state')) -ne 'device') { throw 'The selected device is not ready.' }
$model = Invoke-DeviceCommand -Arguments @('shell', 'getprop', 'ro.product.model')
$android = Invoke-DeviceCommand -Arguments @('shell', 'getprop', 'ro.build.version.release')
$sdk = Invoke-DeviceCommand -Arguments @('shell', 'getprop', 'ro.build.version.sdk')
$install = Invoke-DeviceCommand -Arguments @('install', '--user', '0', '-r', $apkPath)
if ($install -notmatch '(?m)^Success\s*$') { throw "APK installation did not confirm success: $install" }
$launch = if (!$NoLaunch) {
    Invoke-DeviceCommand -Arguments @('shell', 'am', 'start', '--user', '0', '-n', 'com.stocksleep.app/.MainActivity')
} else { 'Not requested' }
$record = [ordered]@{
    installed_at_utc = [DateTime]::UtcNow.ToString('o')
    serial = $DeviceSerial
    user = 0
    model = $model
    android = $android
    sdk = [int]$sdk
    package = 'com.stocksleep.app'
    apk = $apkPath
    sha256 = $sha256
    install = $install
    launch = $launch
    audible_test_performed = $false
    fcm_verified = $false
    market_feed_verified = $false
}
$record | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $artifactRoot 'android-install-record.json') -Encoding utf8
$record | ConvertTo-Json
