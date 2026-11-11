@echo off
rem Local TEST server for the cloud-to-onprem port (see docs).
rem Separate database (SafetyOps_Test), separate upload folder, does NOT read .env.onprem.
rem The production server on port 8000, the SafetyOps database and uploads\ are never touched.
rem Keep this file ASCII-only: chcp 65001 below makes cmd re-read the rest of the file,
rem and multibyte comments shift the offsets (lines get cut, cd target garbled).
rem First time: create the DB and seed templates + demo accounts:
rem   set SAFETYOPS_NO_ENV_FILE=1 ^& set MSSQL_DATABASE=SafetyOps_Test ^& python -m app.seed
cd /d "%~dp0..\onprem"
chcp 65001 >nul
set SAFETYOPS_NO_ENV_FILE=1
set MSSQL_DATABASE=SafetyOps_Test
set UPLOAD_DIR=%TEMP%\safetyops_test\uploads
rem Logs (audit.log) away from the production logs folder
set LOG_DIR=%TEMP%\safetyops_test\logs
set AUTH_MODE=local
set SECRET_KEY=test-secret-0123456789abcdef
set PRIMARY_SITE_CODE=BD04
rem Show the ported pages (sign flow, records, worklog DB, admin) on this server
set FORMS_ONPREM=true
rem Fake tokens used by backend\tools\e2e_onprem.py
set WALL_INGEST_TOKEN=t0ken
set SITE_AGENT_TOKEN=agent-t0ken
rem Fake CCTV config so the CCTV pages and the remote review endpoints exist (nothing is captured:
rem the snapshot collector is not scheduled here; port 9 is unreachable for the live view)
set "CCTV_SNAP_SOURCES=[{"name":"T","url":"http://127.0.0.1:9","channels":[1]}]"
set CCTV_REVIEW_TOKEN=review-t0ken-0123456789abcdef-e2e
set PYTHONIOENCODING=utf-8
if not exist "%UPLOAD_DIR%" mkdir "%UPLOAD_DIR%"
rem Phone test on company Wi-Fi: add a second arg  lan  (binds 0.0.0.0).
rem Needs an inbound firewall rule for this port (Private/Domain) - ask before adding one.
rem Demo accounts and fake tokens are exposed on the LAN while it runs; stop it after testing.
set BIND=127.0.0.1
if /i "%2"=="lan" set BIND=0.0.0.0
rem Start through app.serve (same as production: dual-stack sockets), so e2e also covers it
set HOST=%BIND%
set PORT=%1
python -m app.serve
