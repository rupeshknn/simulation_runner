@echo off
rem Status tables of the simulations on the sim PCs (sim_status.py): one table per PC, one row per device.
rem Double-click: stays open and updates every 10 minutes. In a terminal: "status.bat --watch 5" (minutes),
rem "status.bat --watch --all"; for the tables just once: python sim_status.py
setlocal
set "PY=%USERPROFILE%\miniforge3\envs\gds\python.exe"
if not exist "%PY%" (echo ERROR: no gds env python at %PY% & pause & exit /b 2)
title sim status
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
set "ARGS=%*"
if not defined ARGS set "ARGS=--watch"
"%PY%" "%~dp0sim_status.py" %ARGS%
rem keep the window open after a double-click
echo %cmdcmdline% | "%SystemRoot%\System32\find.exe" /i "%~nx0" >nul && pause
exit /b 0
