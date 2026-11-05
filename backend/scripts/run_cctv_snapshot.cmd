@echo off
rem CCTV random snapshots for AI hazard review (SafetyOps-CctvSnapshot, every 10 min; captures only at the day's random slots).
chcp 65001 >nul
cd /d "%~dp0..\onprem"
set PYTHONIOENCODING=utf-8
python -m collectors.cctv_snapshot >> "%~dp0..\..\logs\cctv_snapshot.log" 2>&1
