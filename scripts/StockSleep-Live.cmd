@echo off
setlocal
set "check="
if not "%~2"=="" goto usage
if /i "%~1"=="--check-config" (
    set "check=--check-config"
) else if not "%~1"=="" (
    goto usage
)
if not defined check (
    echo StockSleep LIVE - real phone alarms for rules you enable.
    echo KIS uses an unencrypted WebSocket. The PC stays awake while running.
    echo Keep this window open. Press Ctrl+C to stop.
)
"%~dp0..\server\.venv\Scripts\python.exe" -E -s -B "%~dp0run-pc-server.py" --config "%~dp0..\server\.env.pc-relay" --personal-live --allow-unencrypted-ws --max-trade-age-seconds 5 --require-existing-db --watchdog --keep-awake %check%
set "result=%errorlevel%"
if not defined check if not "%result%"=="0" pause
exit /b %result%
:usage
echo Usage: StockSleep-Live.cmd [--check-config]
exit /b 2
