@echo off
rem Worklog collector, single shot per trigger (SafetyOps-Worklog, every 15 min).
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
"%PY%" -m collectors.worklog >> "%LOGDIR%\worklog.log" 2>&1
