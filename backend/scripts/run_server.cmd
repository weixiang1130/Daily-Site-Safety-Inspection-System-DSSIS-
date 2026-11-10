@echo off
rem SafetyOps war-room API server. Auto-restarts if it crashes.
rem Managed by Task Scheduler (SafetyOps-Server: at logon on a laptop, at startup under a service account on a server).
rem app.serve reads .env.onprem: HTTPS when TLS_CERT_FILE/TLS_KEY_FILE are set.
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
rem Default: the war-room screen shows the board without login (as before).
rem Put PUBLIC_DASHBOARD=false in .env.onprem to require login; the settings file then decides.
if not defined CFG_PUBLIC_DASHBOARD set PUBLIC_DASHBOARD=true
:loop
"%PY%" -m app.serve >> "%LOGDIR%\server.log" 2>&1
rem Wait before restart so a bind conflict does not spin the CPU.
timeout /t 10 /nobreak >nul
goto loop
