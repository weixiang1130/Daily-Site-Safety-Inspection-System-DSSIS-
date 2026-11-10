@echo off
rem Shared setup for every run_*.cmd. Keep ASCII-only. Sets LOGDIR, PY and CFG_* values.
rem The only configuration is the settings file .env.onprem in the app root (IT policy:
rem one settings file, no environment variables). Keys read here: LOG_DIR, DATA_DIR,
rem PUBLIC_DASHBOARD (informational). Write them as KEY=value with no spaces around the equals sign.
set "CFG=%~dp0..\..\.env.onprem"
set "CFG_LOG_DIR="
set "CFG_DATA_DIR="
set "CFG_PUBLIC_DASHBOARD="
if exist "%CFG%" for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%CFG%") do (
  if /i "%%A"=="LOG_DIR" set "CFG_LOG_DIR=%%B"
  if /i "%%A"=="DATA_DIR" set "CFG_DATA_DIR=%%B"
  if /i "%%A"=="PUBLIC_DASHBOARD" set "CFG_PUBLIC_DASHBOARD=%%B"
)
set "LOGDIR=%~dp0..\..\logs"
if defined CFG_DATA_DIR set "LOGDIR=%CFG_DATA_DIR%\logs"
if defined CFG_LOG_DIR set "LOGDIR=%CFG_LOG_DIR%"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
rem Prefer the app's own venv so the service account does not depend on PATH.
set "PY=python"
if exist "%~dp0..\..\.venv\Scripts\python.exe" set "PY=%~dp0..\..\.venv\Scripts\python.exe"
