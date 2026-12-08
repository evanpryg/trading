@echo off
rem Starlight AI Core - jalankan supervisor di jendela konsol (Ctrl+C untuk berhenti dengan rapi).
setlocal
title Starlight AI Core
cd /d "%~dp0.."
set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] Python venv tidak ditemukan: %PY%
  pause
  exit /b 1
)
echo [Starlight] Migrasi database...
"%PY%" -m starlight_agent migrate
if errorlevel 1 (
  echo [ERROR] Migrasi gagal. Lihat logs\cli.log
  pause
  exit /b 1
)
echo [Starlight] Menjalankan supervisor. Tekan Ctrl+C untuk berhenti.
"%PY%" -m starlight_agent supervisor
set "RC=%ERRORLEVEL%"
if "%RC%"=="3" echo [Starlight] Supervisor sudah berjalan di proses lain.
echo [Starlight] Supervisor selesai (kode %RC%).
endlocal & exit /b %RC%
