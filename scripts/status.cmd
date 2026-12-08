@echo off
rem Tampilkan status supervisor, worker, task aktif dan robot toko.
setlocal
cd /d "%~dp0.."
"%~dp0..\.venv\Scripts\python.exe" -m starlight_agent status
set "RC=%ERRORLEVEL%"
if /i not "%~1"=="/nopause" pause
endlocal & exit /b %RC%
