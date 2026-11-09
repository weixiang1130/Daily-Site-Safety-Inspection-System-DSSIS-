@echo off
rem SafetyOps war-room API server. Auto-restarts if it crashes.
rem Managed by Task Scheduler (SafetyOps-Server, at logon).
rem app.serve reads .env.onprem: HTTPS when TLS_CERT_FILE/TLS_KEY_FILE are set.
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
set PUBLIC_DASHBOARD=true
:loop
python -m app.serve >> "%~dp0..\..\logs\server.log" 2>&1
rem Wait before restart so a bind conflict does not spin the CPU.
timeout /t 10 /nobreak >nul
goto loop
