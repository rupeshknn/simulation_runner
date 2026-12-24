@echo off
rem Live view of the jobs the SimulationRunner is running on the sim PCs (reads the queue folders on the share).
rem Usage: double-click, or run "simulation_runner\track.bat" in a terminal. Ctrl+C to quit.
setlocal
rem the gds env's python directly: "mamba run" holds back console output, which breaks the live display
set "PY=%USERPROFILE%\miniforge3\envs\gds\python.exe"
if not exist "%PY%" (echo ERROR: no gds env python at %PY% & pause & exit /b 2)
title sim jobs
rem UTF-8 for the bar characters
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
"%PY%" "%~dp0sim_track.py"
