@echo off
rem Shared setup for every run_*.cmd. Keep ASCII-only. Sets PY and LOGDIR.
rem The only configuration is .env.onprem in the app root (IT policy: one settings file,
rem no environment variables). The log folder is resolved by Python (app\paths.py log_dir:
rem LOG_DIR, else DATA_DIR\logs, else <app>\logs) with the same parser the app uses.
rem PY prefers the app's own venv so the service account does not depend on PATH.
set "PY=python"
if exist "%~dp0..\..\.venv\Scripts\python.exe" set "PY=%~dp0..\..\.venv\Scripts\python.exe"
set "LOGDIR="
for /f "usebackq delims=" %%L in (`""%PY%" -m app.paths" 2^>nul`) do set "LOGDIR=%%L"
if not defined LOGDIR set "LOGDIR=%~dp0..\..\logs"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
