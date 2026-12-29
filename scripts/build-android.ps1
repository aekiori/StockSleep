param(
    [string]$GradleExecutable = '',
    [string]$SdkPath = $env:ANDROID_HOME,
    [string]$JavaPath = $env:JAVA_HOME
)

$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$androidRoot = Join-Path $repoRoot 'android'
$artifactRoot = Join-Path $repoRoot 'artifacts'
New-Item -ItemType Directory -Path $artifactRoot -Force | Out-Null

if (!$GradleExecutable) {
    $bundledGradle = Join-Path $repoRoot '.tools\gradle-8.13\bin\gradle.bat'
    $GradleExecutable = if (Test-Path -LiteralPath $bundledGradle) { $bundledGradle } else { Join-Path $androidRoot 'gradlew.bat' }
}
if (!(Test-Path -LiteralPath $GradleExecutable)) { throw 'Gradle 8.13 or the generated wrapper is required.' }
if ($SdkPath) { $env:ANDROID_HOME = $SdkPath }
if ($JavaPath) { $env:JAVA_HOME = $JavaPath }
$env:GRADLE_USER_HOME = Join-Path $repoRoot '.gradle-user'
$runStamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$logPath = Join-Path $artifactRoot "android-build-$runStamp.log"
$gradleTasks = @(':app:assembleDebug', ':app:testDebugUnitTest', ':app:lintDebug')
if (!(Test-Path -LiteralPath (Join-Path $androidRoot 'gradle\wrapper\gradle-wrapper.jar'))) {
    $gradleTasks = @('wrapper', '--gradle-version', '8.13', '--distribution-type', 'bin',
        '--gradle-distribution-sha256-sum', '20f1b1176237254a6fc204d8434196fa11a4cfb387567519c61556e8710aed78') + $gradleTasks
}

Push-Location $androidRoot
try {
    & $GradleExecutable @gradleTasks --no-daemon --console=plain 2>&1 | Tee-Object -FilePath $logPath
    $buildExit = $LASTEXITCODE
} finally { Pop-Location }
if ($buildExit -ne 0) { throw "Android build or checks failed. See $logPath" }

$sourceApk = Join-Path $androidRoot 'app\build\outputs\apk\debug\app-debug.apk'
$deliveryApk = Join-Path $artifactRoot 'StockSleep-debug.apk'
Copy-Item -LiteralPath $sourceApk -Destination $deliveryApk -Force
$manifest = [ordered]@{
    built_at_utc = [DateTime]::UtcNow.ToString('o')
    apk = $deliveryApk
    sha256 = (Get-FileHash -LiteralPath $deliveryApk -Algorithm SHA256).Hash.ToLowerInvariant()
    checks = @('assembleDebug', 'testDebugUnitTest', 'lintDebug')
    log = $logPath
    device_verified = $false
    fcm_verified = $false
    market_feed_verified = $false
}
$manifest | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $artifactRoot 'android-build-manifest.json') -Encoding utf8
$manifest | ConvertTo-Json
