@echo off
rem Minta supervisor berhenti dengan rapi (semua worker dihentikan dulu).
setlocal
cd /d "%~dp0.."
"%~dp0..\.venv\Scripts\python.exe" -m starlight_agent stop
set "RC=%ERRORLEVEL%"
endlocal & exit /b %RC%
