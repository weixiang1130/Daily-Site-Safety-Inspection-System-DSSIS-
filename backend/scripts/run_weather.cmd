@echo off
rem Weather collector, single shot per trigger (SafetyOps-Weather, every 15 min).
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
"%PY%" -m collectors.weather >> "%LOGDIR%\weather.log" 2>&1
