@echo off
setlocal
powershell.exe -NoLogo -NoProfile -File "%~dp0start-testagent.ps1" %*
if errorlevel 1 (
    echo TestAgent could not start. See the message above for details.
    if not defined CI pause
    exit /b 1
)
