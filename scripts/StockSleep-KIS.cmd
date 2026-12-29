@echo off
setlocal
"%~dp0..\server\.venv\Scripts\pythonw.exe" -I -B "%~dp0kis_credentials.py"
