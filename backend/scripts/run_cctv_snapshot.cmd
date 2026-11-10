@echo off
rem CCTV random snapshots for AI hazard review (SafetyOps-CctvSnapshot, every 10 min; captures only at the day's random slots).
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
"%PY%" -m collectors.cctv_snapshot >> "%LOGDIR%\cctv_snapshot.log" 2>&1
