@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_windows.ps1" -Launch
set "PVI_EXIT=%ERRORLEVEL%"
if not "%PVI_EXIT%"=="0" pause
exit /b %PVI_EXIT%
