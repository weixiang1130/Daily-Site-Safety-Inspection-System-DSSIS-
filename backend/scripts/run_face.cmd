@echo off
rem Headcount from the face-recognition device (SafetyOps-Face, every 5 min).
rem Aggregate counts only; never calls the person/face endpoints.
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
"%PY%" -m collectors.face >> "%LOGDIR%\face.log" 2>&1
