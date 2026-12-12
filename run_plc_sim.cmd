@echo off
setlocal
cd /d "%~dp0"
if "%~1"=="" (py -3.11 src\tools\plc_sim.py) else (py -3.11 src\tools\plc_sim.py %~1)
if errorlevel 1 pause
