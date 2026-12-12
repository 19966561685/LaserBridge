@echo off
setlocal
cd /d "%~dp0"
if "%~1"=="" (py -3.11 src\tools\laser_sim.py) else (py -3.11 src\tools\laser_sim.py %~1)
if errorlevel 1 pause
