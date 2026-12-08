@echo off
rem Backup database sekarang (online, aman walau supervisor sedang jalan).
setlocal
cd /d "%~dp0.."
"%~dp0..\.venv\Scripts\python.exe" -m starlight_agent backup
set "RC=%ERRORLEVEL%"
endlocal & exit /b %RC%
