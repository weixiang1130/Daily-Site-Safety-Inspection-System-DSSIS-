@echo off
rem Daily SQL Server backup with verify (SafetyOps-Backup). See backend\tools\backup_db.py.
rem Keep this file ASCII-only.
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
call "%~dp0_common.cmd"
"%PY%" "%~dp0..\tools\backup_db.py" >> "%LOGDIR%\backup.log" 2>&1
