@echo off
rem OSHA news collector, single shot per trigger (SafetyOps-OshaNews, every 6 hours).
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
"%PY%" -m collectors.osha_news >> "%LOGDIR%\osha_news.log" 2>&1
