@echo off
rem Double-click: starts LMS, opens the dashboard and looks for the belt and the rover.
rem The first time it also installs everything LMS needs (README.md).
rem   START_LMS.bat -Simulator -MockRover     without any hardware: pretend cows and a pretend rover
title LMS
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File infra\first_setup.ps1
if errorlevel 1 goto end
powershell -NoProfile -ExecutionPolicy Bypass -File infra\run_all.ps1 %*
echo.
.venv\Scripts\python.exe infra\live.py
:end
echo.
pause
