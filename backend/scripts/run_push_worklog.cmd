@echo off
rem Worklog DB push to the INTRANET after cutover (SafetyOps-PushWorklog, daily 00:07).
rem Registered only by setup_onprem_host.ps1 -Cutover / cutover.ps1. Keep this file ASCII-only.
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
"%PY%" "%~dp0..\tools\push_worklog_onprem.py" >> "%LOGDIR%\push_worklog.log" 2>&1
