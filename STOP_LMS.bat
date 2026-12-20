@echo off
rem Double-click: stops everything START_LMS.bat started on this laptop. The rover itself stays on.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File infra\stop_all.ps1
pause
